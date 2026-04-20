"""
企业信息补全服务
混合方案：预购数据(天眼查/启信宝) + 实时爬虫 + LLM推断
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from typing import Optional

from agent_app.config import Settings
from agent_app.llm_client import LLMClient
from agent_app.schemas import Lead, LeadEnrichment


# ── 预购数据API（天眼查/启信宝占位）─────────────────────────────────────────

def _parse_size(size_str: str) -> str:
    """解析人员规模"""
    if not size_str:
        return ""
    # 尝试提取数字范围
    m = re.search(r'(\d+)[-~](\d+)', size_str)
    if m:
        return f"{m.group(1)}-{m.group(2)}人"
    m2 = re.search(r'([\d]+)\s*[人名]', size_str)
    if m2:
        return f"{m2.group(1)}人"
    return size_str


def _parse_financing(stage_str: str) -> str:
    """解析融资阶段"""
    stages = ["种子轮", "天使轮", "Pre-A", "A轮", "A+轮", "B轮", "B+轮", "C轮", "D轮", "E轮", "Pre-IPO", "IPO", "上市公司"]
    for s in stages:
        if s in stage_str:
            return s
    return stage_str


async def enrich_from_api(company_name: str, website: str = "") -> Optional[LeadEnrichment]:
    """
    从预购数据API补全（天眼查/启信宝）
    当前为占位实现，返回模拟数据。
    实际接入时替换为真实API调用。
    """
    # TODO: 接入天眼查或启信宝API
    # 真实实现示例（伪代码）:
    # resp = httpx.get(f"https://api.tianyancha.com/v4/company/{company_name}", headers={...})
    # data = resp.json()
    # return LeadEnrichment(...)

    await asyncio.sleep(0.1)  # 模拟API延迟
    return None  # 暂不启用，返回None走实时爬虫


# ── 实时爬虫补全 ─────────────────────────────────────────────────────────────

async def _crawl_company_info(url: str) -> dict:
    """爬取公司官网信息"""
    from agent_app.lead_extraction import crawl_url_with_playwright

    text = await crawl_url_with_playwright(url, timeout=10.0)
    if not text:
        return {}
    return {"text": text[:5000]}


async def _search_company_news(company_name: str) -> str:
    """搜索公司近期动态"""
    from agent_app.lead_extraction import search_ddg

    query = f"{company_name} 融资 动态 扩张 招聘 2024 2025"
    results = await search_ddg(query, max_results=5)
    if not results:
        return ""
    snippets = [r.get("body", "")[:200] for r in results if r.get("body")]
    return "\n".join(snippets)


async def enrich_from_crawl(company_name: str, website: str = "") -> LeadEnrichment:
    """
    通过实时爬虫补全公司信息
    流程：爬官网 → 搜索新闻 → LLM推断行业/规模/痛点
    """
    llm = LLMClient(Settings())
    crawl_texts = []

    # 1. 爬官网（如有）
    if website:
        try:
            text = await _crawl_company_info(website)
            if text:
                crawl_texts.append(f"=== 官网内容 ===\n{text.get('text', '')}")
        except Exception:
            pass

    # 2. 搜索新闻
    try:
        news_text = await _search_company_news(company_name)
        if news_text:
            crawl_texts.append(f"=== 新闻动态 ===\n{news_text}")
    except Exception:
        pass

    # 3. LLM推断补全
    combined = "\n\n".join(crawl_texts) if crawl_texts else ""

    system_prompt = """你是一个企业情报分析助手。根据以下信息推断目标公司的画像信息。
返回JSON格式，包含以下字段：
- location: 公司总部所在地（如"深圳"、"杭州"）
- industry: 所属行业（如"跨境电商"、"SaaS"、"DTC品牌"）
- company_size: 推断的人员规模（如"50-200人"、"200-500人"，如无法推断留空）
- financing_stage: 推断的融资阶段（如"A轮"、"B轮"、"可能已盈利"，如无法推断留空）
- business_description: 公司主营业务一句话描述
- tags: 3-5个相关标签数组（如["跨境电商","出海","DTC品牌","社交电商"）
- employee_growth: 人员增长情况（如"快速扩张中"、"稳定"、"缩编"，如无法推断留空）
只基于提供的信息进行合理推断，不要编造无法从文本中确认的信息。"""

    info_prefix = "已获取信息：\n" + combined if combined else "无外部信息，需要你仅凭公司名称进行合理推断（如公司名称中包含行业关键词）。"
    user_prompt = f"公司名称：{company_name}\n\n{info_prefix}"

    schema_hint = {
        "location": "", "industry": "", "company_size": "",
        "financing_stage": "", "business_description": "",
        "tags": [], "employee_growth": ""
    }

    try:
        result, _ = llm.generate_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            schema_hint=schema_hint,
            timeout=30.0,
        )
        return LeadEnrichment(
            location=result.get("location", ""),
            industry=result.get("industry", ""),
            company_size=result.get("company_size", ""),
            financing_stage=result.get("financing_stage", ""),
            business_description=result.get("business_description", ""),
            tags=result.get("tags", []),
            employee_growth=result.get("employee_growth", ""),
            enrichment_source="crawl+llm",
            enriched_at=datetime.utcnow(),
        )
    except Exception:
        return LeadEnrichment(enrichment_source="llm_inference", enriched_at=datetime.utcnow())


# ── 主补全入口 ────────────────────────────────────────────────────────────────

async def enrich_lead(lead: Lead) -> tuple[Lead, bool]:
    """
    对线索进行信息补全
    返回：(补全后的线索, 是否成功补全)
    """
    # 优先尝试预购数据API
    api_enrichment = await enrich_from_api(lead.company, lead.website)
    if api_enrichment:
        lead.enrichment = api_enrichment
        return lead, True

    # 降级到实时爬虫+LLM
    if lead.website or lead.industry or lead.notes:
        try:
            enrichment = await enrich_from_crawl(lead.company, lead.website)
            lead.enrichment = enrichment
            return lead, bool(enrichment.location or enrichment.industry)
        except Exception:
            pass

    return lead, False


async def enrich_leads_batch(leads: list[Lead]) -> list[tuple[Lead, bool]]:
    """
    批量补全线索，并发控制（避免对同一公司重复爬取）
    """
    # 并发限制：最多5个同时运行
    semaphore = asyncio.Semaphore(5)
    seen_companies: set[str] = set()

    async def _enrich_one(lead: Lead) -> tuple[Lead, bool]:
        async with semaphore:
            # 避免同一公司重复爬取
            key = lead.company.lower().strip()
            if key in seen_companies:
                return lead, False
            seen_companies.add(key)

            # 限速：同一公司至少间隔2秒
            await asyncio.sleep(0.5)
            return await enrich_lead(lead)

    results = await asyncio.gather(*[_enrich_one(l) for l in leads], return_exceptions=True)

    enriched = []
    for r in results:
        if isinstance(r, Exception):
            enriched.append((leads[len(enriched)], False))
        else:
            enriched.append(r)

    return enriched
