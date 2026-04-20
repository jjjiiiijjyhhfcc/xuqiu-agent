from __future__ import annotations

import asyncio
import io
from typing import Optional

from agent_app.config import Settings
from agent_app.llm_client import LLMClient
from agent_app.schemas import Lead


# ── Document text extraction ──


def extract_text_from_file(file_bytes: bytes, filename: str) -> str:
    """
    Extract text from file using markitdown-inspired approach.
    Supports: txt, pdf, docx, xlsx, csv, html, json, xml, pptx, md
    """
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if ext == "txt" or ext == "md":
        return file_bytes.decode("utf-8", errors="replace")

    if ext == "csv":
        text = file_bytes.decode("utf-8", errors="replace")
        return _csv_to_markdown(text)

    if ext == "json":
        import json
        try:
            data = json.loads(file_bytes.decode("utf-8", errors="replace"))
            return json.dumps(data, indent=2, ensure_ascii=False)
        except Exception:
            return file_bytes.decode("utf-8", errors="replace")

    if ext == "xml" or ext == "html" or ext == "htm":
        return _html_to_text(file_bytes)

    if ext == "pdf":
        import pdfplumber

        text_parts: list[str] = []
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for page in pdf.pages:
                page_text = page.extract_text()
                if page_text:
                    text_parts.append(page_text)
                tables = page.extract_tables()
                for table in tables:
                    if table:
                        text_parts.append(_table_to_markdown(table))
        return "\n\n".join(text_parts)

    if ext == "docx":
        from docx import Document

        doc = Document(io.BytesIO(file_bytes))
        parts: list[str] = []
        for para in doc.paragraphs:
            if para.text.strip():
                if para.style and para.style.name and para.style.name.startswith("Heading"):
                    level = para.style.name.replace("Heading", "").strip()
                    prefix = "#" * (int(level) if level.isdigit() else 1)
                    parts.append(f"{prefix} {para.text}")
                else:
                    parts.append(para.text)
        for table in doc.tables:
            rows = []
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                rows.append(cells)
            if rows:
                parts.append(_table_to_markdown(rows))
        return "\n\n".join(parts)

    if ext == "xlsx" or ext == "xls":
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
            all_text: list[str] = []
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                all_text.append(f"## Sheet: {sheet_name}")
                rows = []
                for row in ws.iter_rows(values_only=True):
                    rows.append([str(c) if c is not None else "" for c in row])
                if rows:
                    all_text.append(_table_to_markdown(rows))
            return "\n\n".join(all_text)
        except ImportError:
            raise ValueError("需要安装 openpyxl 以支持 Excel 文件")

    if ext == "pptx":
        try:
            from pptx import Presentation
            prs = Presentation(io.BytesIO(file_bytes))
            slide_texts: list[str] = []
            for i, slide in enumerate(prs.slides, 1):
                texts = []
                for shape in slide.shapes:
                    if shape.has_text_frame:
                        for para in shape.text_frame.paragraphs:
                            if para.text.strip():
                                texts.append(para.text)
                if texts:
                    slide_texts.append(f"## Slide {i}\n" + "\n".join(texts))
            return "\n\n".join(slide_texts)
        except ImportError:
            raise ValueError("需要安装 python-pptx 以支持 PPT 文件")

    raise ValueError(f"不支持的文件类型: .{ext}（支持 txt/pdf/docx/xlsx/pptx/csv/html/json）")


def _csv_to_markdown(csv_text: str) -> str:
    import csv as csv_mod
    reader = csv_mod.reader(io.StringIO(csv_text))
    rows = [row for row in reader]
    return _table_to_markdown(rows) if rows else csv_text


def _table_to_markdown(rows: list) -> str:
    if not rows:
        return ""
    header = rows[0]
    lines = ["| " + " | ".join(str(c) for c in header) + " |"]
    lines.append("| " + " | ".join("---" for _ in header) + " |")
    for row in rows[1:]:
        padded = list(row) + [""] * (len(header) - len(row))
        lines.append("| " + " | ".join(str(c) for c in padded[:len(header)]) + " |")
    return "\n".join(lines)


def _html_to_text(file_bytes: bytes) -> str:
    import re
    text = file_bytes.decode("utf-8", errors="replace")
    text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def extract_text_from_files(files: list[tuple[bytes, str]]) -> str:
    parts: list[str] = []
    for file_bytes, filename in files:
        text = extract_text_from_file(file_bytes, filename)
        if text.strip():
            parts.append(f"=== {filename} ===\n{text}")
    return "\n\n".join(parts)


# ── LLM-based lead extraction ──


_SYSTEM_PROMPT = """\
你是一个销售线索提取助手。从用户提供的文本中提取潜在客户（公司/组织）信息。
对于每个识别出的公司，提取以下字段：

【基本信息】
- company: 公司名称（必填）
- website: 公司网址
- industry: 所属行业（如：电商、SaaS、制造业等）
- business_model: 商业模式（B2B/B2C/B2B2C/平台型等）

【联系方式】（如有）
- contact_name: 联系人姓名
- contact_title: 联系人职位
- email: 邮箱
- phone: 电话
- linkedin: LinkedIn主页
- twitter: Twitter/X主页

【公司信息】
- country: 国家
- city: 城市
- address: 详细地址
- employee_size: 员工规模（如：50-100人、200-500人）
- revenue: 营收规模（如：千万级、亿级）
- founding_year: 成立年份

【销售洞察】
- pain_point: 该公司可能面临的痛点（根据上下文推断）
- notes: 其他有用信息（如：近期动态、融资历史等）

只提取明确提到的公司。只填你有把握的字段，其他留空字符串。
返回JSON数组，每个元素是一个公司线索。
"""

_SCHEMA_HINT = {
    "leads": [
        {
            "company": "",
            "website": "",
            "industry": "",
            "business_model": "",
            "contact_name": "",
            "contact_title": "",
            "email": "",
            "phone": "",
            "linkedin": "",
            "twitter": "",
            "country": "",
            "city": "",
            "address": "",
            "employee_size": "",
            "revenue": "",
            "founding_year": "",
            "pain_point": "",
            "notes": ""
        }
    ]
}


def extract_leads_from_text(
    settings: Settings,
    text: str,
    source_label: str = "",
) -> list[Lead]:
    llm = LLMClient(settings)

    user_prompt = f"来源: {source_label}\n\n请从以下文本中提取销售线索：\n\n{text[:8000]}"
    result, _usage = llm.generate_json(
        system_prompt=_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        schema_hint=_SCHEMA_HINT,
    )

    raw_leads = result.get("leads", [])
    leads: list[Lead] = []
    for item in raw_leads:
        company = (item.get("company") or "").strip()
        if not company:
            continue
        leads.append(
            Lead(
                company=company,
                website=(item.get("website") or "").strip(),
                industry=(item.get("industry") or "").strip(),
                pain_point=(item.get("pain_point") or "").strip(),
                notes=(item.get("notes") or "").strip(),
                contact_name=(item.get("contact_name") or "").strip(),
                contact_title=(item.get("contact_title") or "").strip(),
                email=(item.get("email") or "").strip(),
                phone=(item.get("phone") or "").strip(),
                linkedin=(item.get("linkedin") or "").strip(),
                twitter=(item.get("twitter") or "").strip(),
                country=(item.get("country") or "").strip(),
                city=(item.get("city") or "").strip(),
                address=(item.get("address") or "").strip(),
                employee_size=(item.get("employee_size") or "").strip(),
                revenue=(item.get("revenue") or "").strip(),
                business_model=(item.get("business_model") or "").strip(),
                founding_year=(item.get("founding_year") or "").strip(),
            )
        )
    return leads


# ── Search and crawling (async for use inside FastAPI) ──


async def search_ddg(keyword: str, max_results: int = 10) -> list[dict]:
    from ddgs import DDGS

    def _sync_search():
        results: list[dict] = []
        try:
            with DDGS(timeout=20) as ddgs:
                for r in ddgs.text(keyword, max_results=max_results):
                    results.append({
                        "title": r.get("title", ""),
                        "href": r.get("href", ""),
                        "body": r.get("body", ""),
                    })
        except Exception:
            pass
        return results

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _sync_search)


async def crawl_url_with_playwright(url: str, timeout: float = 15.0) -> str:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        try:
            await page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
            await page.wait_for_load_state("networkidle", timeout=timeout * 1000)
            text = await page.inner_text("body")
        except Exception:
            text = ""
        finally:
            await browser.close()
    return text


async def crawl_url_with_mcp(url: str, max_length: int = 5000) -> str:
    """使用 MCP fetch 工具抓取网页内容"""
    from agent_app.mcp_client import async_call_mcp_fetch
    try:
        text = await async_call_mcp_fetch(url, max_length=max_length)
        return text
    except Exception:
        return ""


async def crawl_url(url: str, timeout: float = 15.0, max_length: int = 5000) -> str:
    """
    抓取网页内容，优先使用 MCP fetch，失败时使用 Playwright
    """
    # 1. 优先尝试 MCP fetch
    try:
        text = await crawl_url_with_mcp(url, max_length=max_length)
        if text and len(text) > 100:
            return text
    except Exception:
        pass

    # 2. 后备使用 Playwright
    try:
        text = await crawl_url_with_playwright(url, timeout=timeout)
        return text
    except Exception:
        return ""


async def crawl_urls_and_extract(urls: list[str], timeout: float = 15.0) -> str:
    semaphore = asyncio.Semaphore(5)

    async def _crawl_one(url: str) -> str:
        async with semaphore:
            text = await crawl_url(url, timeout=timeout)
            if text.strip():
                return f"=== {url} ===\n{text[:3000]}"
            return ""

    results = await asyncio.gather(*[_crawl_one(u) for u in urls], return_exceptions=True)
    parts = [r for r in results if isinstance(r, str) and r]
    return "\n\n".join(parts)
