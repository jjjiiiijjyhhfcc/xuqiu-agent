"""
竞品动态监控系统 — 多源搜索 + 内容抓取 + LLM 分析
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from agent_app.config import settings as _global_settings
from agent_app.llm_client import LLMClient
from agent_app.schemas import SignalAlert, SignalTarget

logger = logging.getLogger(__name__)

# ── 搜索结果缓存 ─────────────────────────────────────────────────────────────

_SEARCH_CACHE: dict[str, tuple[float, list[dict]]] = {}
_CACHE_TTL = 300

_SOURCE_DOMAINS = {
    "36kr.com": "36氪", "itjuzi.com": "IT桔子", "lieyunwang.com": "猎云网",
    "cyzone.cn": "创业邦", "huxiu.com": "虎嗅", "linkedin.com": "LinkedIn",
    "zhihu.com": "知乎", "weibo.com": "微博", "techcrunch.com": "TechCrunch",
    "venturebeat.com": "VentureBeat",
}

SITE_SEARCH_DOMAINS = ["36kr.com", "itjuzi.com"]


def _detect_source_label(url: str) -> str:
    for domain, label in _SOURCE_DOMAINS.items():
        if domain in url:
            return label
    if "twitter.com" in url or "x.com" in url:
        return "Twitter"
    return "网络"


def _cached_or_search(query: str, searcher, max_results: int = 8) -> list[dict]:
    """Sync wrapper: check cache, else call searcher, store result."""
    cache_key = hashlib.md5(query.encode()).hexdigest()
    if cache_key in _SEARCH_CACHE:
        ts, results = _SEARCH_CACHE[cache_key]
        if time.time() - ts < _CACHE_TTL:
            return results
        del _SEARCH_CACHE[cache_key]
    return None


def _store_cache(query: str, results: list[dict]) -> None:
    cache_key = hashlib.md5(query.encode()).hexdigest()
    _SEARCH_CACHE[cache_key] = (time.time(), results)


def _dedup_results(results: list[dict], seen: set[str]) -> list[dict]:
    """Filter results by seen URLs, add new URLs to seen set."""
    out = []
    for r in results:
        href = r.get("href", "")
        if href and href not in seen:
            seen.add(href)
            out.append({
                "title": r.get("title", ""),
                "href": href,
                "body": r.get("body", ""),
                "source": r.get("source", _detect_source_label(href)),
            })
    return out


# ── 搜索 ────────────────────────────────────────────────────────────────────

async def _ddg_search(query: str, max_results: int = 8) -> list[dict]:
    """Cached DuckDuckGo search."""
    from agent_app.lead_extraction import search_ddg

    cached = _cached_or_search(query, None, max_results)
    if cached is not None:
        return cached
    try:
        results = await search_ddg(query, max_results=max_results)
        _store_cache(query, results)
        return results
    except Exception as exc:
        logger.warning("DDG search failed for %r: %s", query, exc)
        return []


async def _search_signals(keywords: list[str], target_name: str) -> list[dict]:
    """
    并发多源搜索：
    1. 通用搜索 target_name
    2. 定向信源搜索 (site:36kr.com etc.)
    3. 关键词扩展搜索
    """
    seen: set[str] = set()
    all_results: list[dict] = []

    main_results = await _ddg_search(target_name, max_results=8)
    all_results.extend(_dedup_results(main_results, seen))

    site_tasks = [
        _ddg_search(f"{target_name} site:{domain}", max_results=3)
        for domain in SITE_SEARCH_DOMAINS
    ]
    kw_tasks = [
        _ddg_search(f"{kw} {target_name}", max_results=3)
        for kw in keywords[:3]
    ]

    batch_results = await asyncio.gather(*(site_tasks + kw_tasks), return_exceptions=True)
    for result in batch_results:
        if isinstance(result, list):
            all_results.extend(_dedup_results(result, seen))

    return all_results


# ── 内容抓取 ──────────────────────────────────────────────────────────────────

async def _scrape_key_articles(raw_results: list[dict], max_articles: int = 3) -> dict[str, str]:
    """抓取前 N 篇文章内容，优先信源域名，不足则取任意 URL。"""

    priority_domains = set(_SOURCE_DOMAINS.keys())

    priority_urls = []
    other_urls = []
    for r in raw_results:
        url = r.get("href", "")
        if not url:
            continue
        if any(d in url for d in priority_domains):
            priority_urls.append(url)
        else:
            other_urls.append(url)

    candidates = (priority_urls + other_urls)[:max_articles]
    if not candidates:
        return {}

    async def _scrape_one(url: str) -> tuple[str, str]:
        try:
            from agent_app.lead_extraction import crawl_url_with_playwright
            content = await asyncio.wait_for(
                crawl_url_with_playwright(url, timeout=8.0),
                timeout=12.0,
            )
            if content and len(content) > 200:
                return url, content[:3000]
        except Exception as exc:
            logger.debug("Scrape failed for %s: %s", url, exc)
        return url, ""

    results = await asyncio.gather(*[_scrape_one(u) for u in candidates])
    return {url: content for url, content in results if content}


# ── LLM 信号分析 ─────────────────────────────────────────────────────────────

_SIGNAL_SYSTEM_PROMPT = """你是一个企业情报分析专家。从搜索结果中提取关于目标公司的重要商业信号。

返回JSON，包含 signals 数组，每项：
- title: 信号标题（10字以内）
- summary: 详细摘要（150字以内），包含关键数据
- signal_type: funding|hiring|product|partnership|m&a|expansion|crisis|news
- priority: hot（融资/并购/扩张/危机）| warm（合作/产品/招聘）| cold（一般）
- source_index: 对应的来源编号（如 1、2、3），用于回溯原文链接

要求：融资信号包含金额和轮次；招聘信号体现规模；摘要中体现具体数据。
只提取与目标公司直接相关的信号，忽略无关内容。"""


def _summarize_signals(
    raw_results: list[dict],
    target_name: str,
    scraped_content: dict[str, str],
) -> list[SignalAlert]:
    if not raw_results:
        return []

    items_text = []
    for i, r in enumerate(raw_results[:12], 1):
        url = r.get("href", "")
        title = r.get("title", "")
        body = scraped_content.get(url, r.get("body", ""))[:500]
        items_text.append(f"[{i}] {r.get('source', '网络')} | {title}\n{body}\n链接: {url}")

    llm = LLMClient(_global_settings)
    schema_hint = {"signals": [{"title": "", "summary": "", "signal_type": "news", "priority": "warm", "source_index": 1}]}

    try:
        result, _ = llm.generate_json(
            system_prompt=_SIGNAL_SYSTEM_PROMPT,
            user_prompt=f"目标公司：{target_name}\n\n情报来源：\n" + "\n---\n".join(items_text),
            schema_hint=schema_hint,
            timeout=30.0,
        )
        signals_raw = result.get("signals", [])
    except Exception as exc:
        logger.error("LLM signal analysis failed for %s: %s", target_name, exc)
        return []

    alerts = []
    for sig in signals_raw:
        source_idx = sig.get("source_index", 0)
        matched_url = ""
        matched_source = "网络"
        if isinstance(source_idx, int) and 1 <= source_idx <= len(raw_results):
            matched = raw_results[source_idx - 1]
            matched_url = matched.get("href", "")
            matched_source = matched.get("source", _detect_source_label(matched_url))

        alerts.append(SignalAlert(
            target_id=0,
            target_name=target_name,
            signal_type=sig.get("signal_type", "news"),
            title=sig.get("title", ""),
            summary=sig.get("summary", ""),
            source_url=matched_url,
            source_label=matched_source,
            priority=sig.get("priority", "warm"),
            created_at=datetime.now(timezone.utc),
        ))

    return alerts


# ── 主入口 ───────────────────────────────────────────────────────────────────

async def check_target_signals(target: SignalTarget) -> list[SignalAlert]:
    """检查单个监控目标：搜索 → 抓取 → LLM分析。"""
    if not target.is_active:
        return []

    search_keywords = target.keywords if target.keywords else [target.name]

    raw_results = await _search_signals(search_keywords, target.name)
    if not raw_results:
        logger.info("No search results for target %s", target.name)
        return []

    scraped_content = await _scrape_key_articles(raw_results, max_articles=3)
    alerts = _summarize_signals(raw_results, target.name, scraped_content)

    for alert in alerts:
        alert.target_id = target.id

    return alerts


async def check_all_signals(targets: list[SignalTarget]) -> list[SignalAlert]:
    """并发检查所有活跃监控目标。"""
    semaphore = asyncio.Semaphore(3)

    async def _check_one(target: SignalTarget) -> list[SignalAlert]:
        async with semaphore:
            return await check_target_signals(target)

    active = [t for t in targets if t.is_active]
    results = await asyncio.gather(*[_check_one(t) for t in active], return_exceptions=True)

    all_alerts = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            logger.error("Signal scan failed for %s: %s", active[i].name, result)
            continue
        all_alerts.extend(result)

    return sorted(
        all_alerts,
        key=lambda a: (0 if a.priority == "hot" else 1 if a.priority == "warm" else 2),
    )
