"""
Chat agent tools — query project data, web search, intelligence, and general skills.
Uses the existing ReAct agent framework.
"""
from __future__ import annotations

import json
import datetime
import asyncio
import ast
import operator
from typing import Optional
from agent_app.react_agent import Tool, AgentExecutor
from agent_app.llm_client import LLMClient
from agent_app.config import settings
from agent_app.storage import Storage
from agent_app.safety import validate_chat_input


_storage_instance: Optional[Storage] = None


def _db() -> Storage:
    global _storage_instance
    if _storage_instance is None:
        settings.ensure_paths()
        _storage_instance = Storage(settings.agent_db_path)
        _storage_instance.init_db()
    return _storage_instance


class _UserContext:
    def __init__(self, user_id: int = 0, role: str = "viewer"):
        self.user_id = user_id
        self.role = role

    def has_permission(self, permission: str) -> bool:
        return Storage.role_has_permission(self.role, permission)

    def require(self, permission: str) -> None:
        if not self.has_permission(permission):
            raise PermissionError(f"权限不足：需要 {permission} 权限")


_current_user_ctx = _UserContext()


def set_chat_user_context(user_id: int, role: str) -> None:
    global _current_user_ctx
    _current_user_ctx = _UserContext(user_id, role)


def _tool_general_info(query: str) -> str:
    now = datetime.datetime.now()
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    return json.dumps({
        "date": now.strftime("%Y年%m月%d日"),
        "time": now.strftime("%H:%M:%S"),
        "weekday": weekdays[now.weekday()],
        "timestamp": now.isoformat(),
        "hint": f"今天是{now.strftime('%Y年%m月%d日')} {weekdays[now.weekday()]}",
    }, ensure_ascii=False)


_SAFE_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub,
    ast.Mult: operator.mul, ast.Div: operator.truediv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
    ast.USub: operator.neg, ast.UAdd: operator.pos,
    ast.FloorDiv: operator.floordiv,
}


def _safe_eval_expr(node):
    if isinstance(node, ast.Expression):
        return _safe_eval_expr(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPS:
        return _SAFE_OPS[type(node.op)](_safe_eval_expr(node.left), _safe_eval_expr(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_OPS:
        return _SAFE_OPS[type(node.op)](_safe_eval_expr(node.operand))
    raise ValueError(f"不支持的表达式: {ast.dump(node)}")


def _tool_calculator(expression: str) -> str:
    clean = expression.strip()
    if not clean:
        return json.dumps({"error": "表达式为空"}, ensure_ascii=False)
    try:
        tree = ast.parse(clean, mode="eval")
        result = _safe_eval_expr(tree)
        return json.dumps({"expression": clean, "result": result}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": f"计算错误: {exc}"}, ensure_ascii=False)


def _tool_text_translate(params: str) -> str:
    try:
        data = json.loads(params)
        text = data.get("text", params)
        target = data.get("target", "en")
    except json.JSONDecodeError:
        text = params
        target = "en"
    llm = LLMClient(settings)
    result, usage = llm.generate_json(
        system_prompt="你是翻译专家。将文本翻译为目标语言，返回JSON {\"translated\": \"...\", \"source_lang\": \"...\", \"target_lang\": \"...\"}",
        user_prompt=f"翻译为{target}: {text}",
        schema_hint={"translated": "", "source_lang": "", "target_lang": ""},
    )
    from agent_app.billing import record_llm_usage
    try:
        record_llm_usage(_db(), settings, usage.input_tokens, usage.output_tokens)
    except Exception:
        pass
    return json.dumps(result, ensure_ascii=False)


def _tool_text_summarize(text: str) -> str:
    llm = LLMClient(settings)
    result, usage = llm.generate_json(
        system_prompt="你是摘要专家。用中文生成简洁摘要，返回JSON {\"summary\": \"...\", \"key_points\": [...]}",
        user_prompt=f"请摘要以下内容:\n{text[:3000]}",
        schema_hint={"summary": "", "key_points": []},
    )
    from agent_app.billing import record_llm_usage
    try:
        record_llm_usage(_db(), settings, usage.input_tokens, usage.output_tokens)
    except Exception:
        pass
    return json.dumps(result, ensure_ascii=False)


def _tool_web_search(query: str) -> str:
    from agent_app.lead_extraction import search_ddg
    try:
        results = asyncio.run(search_ddg(query, max_results=6))
        items = [{"title": r["title"], "url": r["href"], "snippet": r["body"][:200]} for r in results]
        return json.dumps({"query": query, "count": len(items), "results": items}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": f"搜索失败: {exc}"}, ensure_ascii=False)


def _tool_web_crawl(url: str) -> str:
    from agent_app.lead_extraction import crawl_url_with_playwright
    try:
        text = asyncio.run(crawl_url_with_playwright(url.strip(), timeout=10.0))
        if text and len(text) > 100:
            return json.dumps({"url": url, "content": text[:3000], "length": len(text)}, ensure_ascii=False)
        return json.dumps({"url": url, "content": "(页面内容为空或太短)", "length": 0}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": f"抓取失败: {exc}"}, ensure_ascii=False)


def _tool_company_intel(company_name: str) -> str:
    from agent_app.lead_extraction import search_ddg
    name = company_name.strip()

    async def _parallel_search():
        queries = [
            (f"{name} site:36kr.com", "36氪"),
            (f"{name} site:itjuzi.com", "IT桔子"),
            (f"{name} 融资 动态 招聘", "DuckDuckGo"),
        ]
        tasks = [search_ddg(q, max_results=3) for q, _ in queries]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        all_items = []
        for (_, source), result in zip(queries, results):
            if isinstance(result, list):
                for r in result:
                    all_items.append({
                        "title": r["title"], "url": r["href"],
                        "snippet": r["body"][:200], "source": source,
                    })
        return all_items

    try:
        all_results = asyncio.run(_parallel_search())
    except Exception:
        all_results = []

    storage = _db()
    db_signals = storage.search_signal_alerts_by_target(name, limit=5)
    existing_signals = [
        {"title": a["title"], "priority": a["priority"], "type": a["signal_type"], "source": "系统情报库"}
        for a in db_signals
    ]

    return json.dumps({
        "company": name,
        "web_results": all_results[:10],
        "db_signals": existing_signals,
        "total_web": len(all_results),
        "total_db": len(existing_signals),
    }, ensure_ascii=False)


def _tool_industry_research(query: str) -> str:
    from agent_app.lead_extraction import search_ddg
    q = query.strip()
    try:
        results = asyncio.run(search_ddg(f"{q} 行业报告 趋势 2024 2025", max_results=6))
        items = [{"title": r["title"], "url": r["href"], "snippet": r["body"][:200]} for r in results]
        return json.dumps({"query": q, "count": len(items), "results": items}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": f"搜索失败: {exc}"}, ensure_ascii=False)


def _tool_query_leads(query: str) -> str:
    storage = _db()
    q = query.strip()
    if not q or q in "全部所有all":
        total = storage.count_leads()
        rows = storage.list_leads_paged(offset=0, limit=20, search="")
    else:
        total = storage.count_leads_filtered(q)
        rows = storage.list_leads_paged(offset=0, limit=20, search=q)
    leads = [{"id": r["id"], "company": r["company"], "industry": r["industry"] or "", "city": r["city"] or ""} for r in rows]
    return json.dumps({"total": total, "showing": len(leads), "leads": leads}, ensure_ascii=False)


def _tool_query_campaigns(query: str) -> str:
    storage = _db()
    rows = storage.list_campaigns()
    campaigns = [{"id": r["id"], "name": r["name"], "offer": r["offer"], "tone": r["tone"], "goal": r["goal"]} for r in rows]
    return json.dumps({"total": len(campaigns), "campaigns": campaigns[:10]}, ensure_ascii=False)


def _tool_query_signals(query: str) -> str:
    storage = _db()
    alerts = storage.list_signal_alerts(limit=20)
    targets = storage.list_signal_targets()
    result = {
        "targets": len(targets),
        "alerts": len(alerts),
        "recent_alerts": [
            {"target": a["target_name"], "title": a["title"], "priority": a["priority"], "type": a["signal_type"]}
            for a in alerts[:10]
        ],
    }
    return json.dumps(result, ensure_ascii=False)


def _tool_query_stats(query: str) -> str:
    storage = _db()
    stats = storage.dashboard_stats()
    return json.dumps({
        "campaigns": stats["total_campaigns"],
        "drafts": stats["total_drafts"],
        "approved": stats["total_approved"],
        "blocked": stats["total_blocked"],
        "replies": stats["total_replies"],
        "accounts": len(stats["accounts"]),
        "leads": storage.count_leads(),
    }, ensure_ascii=False)


def _tool_query_users(query: str) -> str:
    _current_user_ctx.require("users.view")
    storage = _db()
    users = storage.list_users()
    return json.dumps({
        "total": len(users),
        "users": [{"id": u["id"], "username": u["username"], "role": u["role"], "display_name": u["display_name"]} for u in users],
    }, ensure_ascii=False)


def _tool_create_campaign(params: str) -> str:
    _current_user_ctx.require("campaigns.create")
    try:
        data = json.loads(params)
    except json.JSONDecodeError:
        parts = params.split(",")
        data = {"name": parts[0].strip()} if parts else {}
    name = data.get("name", "").strip()
    if not name:
        return "错误：必须提供活动名称"
    from agent_app.schemas import Campaign
    storage = _db()
    campaign = Campaign(name=name, offer=data.get("offer", "限时优惠"), tone=data.get("tone", "professional"), goal=data.get("goal", "book discovery call"))
    cid = storage.insert_campaign(campaign)
    return json.dumps({"success": True, "campaign_id": cid, "name": name, "note": "活动已创建，请在Web界面中选择线索并规划策略"}, ensure_ascii=False)


def _tool_import_lead(params: str) -> str:
    _current_user_ctx.require("leads.import")
    try:
        data = json.loads(params)
    except json.JSONDecodeError:
        data = {"company": params.strip()}
    company = data.get("company", "").strip()
    if not company:
        return "错误：必须提供公司名称"
    from agent_app.schemas import Lead
    storage = _db()
    lead = Lead(company=company, website=data.get("website", ""), industry=data.get("industry", ""),
                pain_point=data.get("pain_point", ""), source="chat_import")
    inserted, skipped = storage.insert_leads_dedup([lead])
    if skipped:
        return json.dumps({"success": False, "message": f"「{company}」已存在，跳过"}, ensure_ascii=False)
    return json.dumps({"success": True, "message": f"「{company}」已入库"}, ensure_ascii=False)


CHAT_TOOLS = [
    Tool(name="general_info", description="获取当前日期、时间、星期几。用于回答日期/时间相关问题", fn=_tool_general_info),
    Tool(name="calculator", description="安全数学计算器。输入数学表达式如 '123*456' 或 '(100+50)*0.8'", fn=_tool_calculator),
    Tool(name="translate", description="翻译文本。输入JSON {\"text\":\"要翻译的内容\",\"target\":\"en/zh/ja\"} 或直接输入文本", fn=_tool_text_translate),
    Tool(name="summarize", description="摘要/总结长文本。输入需要摘要的文本内容", fn=_tool_text_summarize),
    Tool(name="web_search", description="DuckDuckGo网页搜索。输入搜索关键词", fn=_tool_web_search),
    Tool(name="web_crawl", description="抓取网页内容。输入完整URL", fn=_tool_web_crawl),
    Tool(name="company_intel", description="企业情报多源搜索。输入公司名称", fn=_tool_company_intel),
    Tool(name="industry_research", description="行业研究搜索。输入行业关键词", fn=_tool_industry_research),
    Tool(name="query_leads", description="查询系统线索库。输入搜索关键词或'全部'", fn=_tool_query_leads),
    Tool(name="query_campaigns", description="查询系统营销活动列表", fn=_tool_query_campaigns),
    Tool(name="query_signals", description="查询系统情报信号和监控目标", fn=_tool_query_signals),
    Tool(name="query_stats", description="查询系统统计数据", fn=_tool_query_stats),
    Tool(name="query_users", description="查询系统用户列表（需要users.view权限）", fn=_tool_query_users),
    Tool(name="create_campaign", description="创建营销活动（需要campaigns.create权限）。输入JSON", fn=_tool_create_campaign),
    Tool(name="import_lead", description="导入线索（需要leads.import权限）。输入JSON", fn=_tool_import_lead),
]


CHAT_SYSTEM_EXTRA = """\
你是 Sales Copilot 的全能 AI 助手，拥有以下能力：

【通用技能】general_info / calculator / translate / summarize
【网络搜索】web_search / web_crawl
【企业情报】company_intel(多源并发搜索) / industry_research
【系统数据】query_leads/campaigns/signals/stats/users
【操作】create_campaign / import_lead（需要对应权限）

规则：
- 用中文回答，简洁专业
- 根据问题自动选择最合适的工具
- 涉及公司情报时优先用 company_intel
- 需要最新信息时用 web_search
- 简单问候可直接 final_answer
- 回答时引用数据来源
- 如果工具返回权限错误，告知用户需要联系管理员获取权限
"""


def run_chat(user_message: str, user_id: int = 0, user_role: str = "viewer") -> dict:
    validate_chat_input(user_message)
    set_chat_user_context(user_id, user_role)

    llm = LLMClient(settings)
    agent = AgentExecutor(llm=llm, tools=CHAT_TOOLS, max_steps=6)

    result = agent.run(
        task=user_message,
        output_schema={"reply": "用中文回复用户的消息"},
        context=CHAT_SYSTEM_EXTRA,
    )

    from agent_app.billing import record_llm_usage
    try:
        record_llm_usage(_db(), settings, result.total_tokens, 0)
    except Exception:
        pass

    reply = result.answer.get("reply", "") if result.answer else ""
    if not reply:
        for step in reversed(result.steps):
            if step.observation and step.observation != "(empty)":
                reply = f"查询结果：{step.observation[:500]}"
                break
        if not reply:
            reply = "抱歉，我无法处理这个请求。"

    return {
        "reply": reply,
        "steps": [s.to_dict() for s in result.steps],
        "tokens": result.total_tokens,
    }
