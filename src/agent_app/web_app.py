from __future__ import annotations

import csv
import io
import json
import secrets
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from agent_app.config import settings
from agent_app.services import (
    auto_process_replies,
    campaign_insights,
    campaign_performance,
    classify_replies,
    create_account,
    generate_drafts,
    import_leads_from_bytes,
    import_leads_from_bytes_dedup,
    import_leads_from_csv,
    import_replies_from_bytes,
    import_replies_from_csv,
    list_accounts,
    list_campaigns,
    list_drafts,
    plan_campaign,
    process_stripe_webhook_event,
    reply_stats,
    set_account_plan,
    stats_snapshot,
)
from agent_app.storage import Storage

app = FastAPI(title="Sales Outreach Copilot Web")


@app.on_event("startup")
def _startup_scheduler():
    from agent_app.scheduler import start_scheduler
    start_scheduler()

_cookie_signer = URLSafeTimedSerializer(settings.secret_key)
_COOKIE_MAX_AGE = 86400 * 7

_templates_dir = Path(__file__).resolve().parent / "templates"
_jinja_templates = Jinja2Templates(directory=str(_templates_dir))
_jinja_templates.env.filters["from_json"] = json.loads

import markupsafe
def _nl2br(value):
    escaped = markupsafe.escape(value)
    return markupsafe.Markup(str(escaped).replace('\n', '<br>\n'))

def _md_simple(value):
    import re
    escaped = markupsafe.escape(value)
    text = str(escaped)
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = text.replace('\n', '<br>\n')
    return markupsafe.Markup(text)

_jinja_templates.env.filters["nl2br"] = _nl2br
_jinja_templates.env.filters["md"] = _md_simple


class _Templates:
    """Wrapper that auto-injects current_user into all template contexts."""
    def TemplateResponse(self, request, name, context=None, **kwargs):
        ctx = context or {}
        user = ctx.get("current_user") or _current_user_from_cookie(request)
        ctx["current_user"] = user
        ctx["has_perm"] = lambda p: Storage.role_has_permission(user["role"], p) if user else False
        return _jinja_templates.TemplateResponse(request, name, ctx, **kwargs)


def _current_user_from_cookie(request: Request) -> Optional[dict]:
    raw = request.cookies.get("uid")
    if not raw:
        return None
    try:
        user_id = _cookie_signer.loads(raw, max_age=_COOKIE_MAX_AGE)
        storage = _storage()
        row = storage.get_user(int(user_id))
        if row and row["is_active"]:
            role = row["role"]
            return {
                "id": row["id"], "username": row["username"],
                "display_name": row["display_name"], "role": role,
                "role_label": Storage.role_display_name(role),
            }
    except (BadSignature, SignatureExpired, Exception):
        pass
    return None


def _set_uid_cookie(response: Response, user_id: int) -> None:
    signed = _cookie_signer.dumps(str(user_id))
    response.set_cookie(
        key="uid", value=signed, max_age=_COOKIE_MAX_AGE,
        httponly=True, samesite="lax",
        secure=settings.is_production,
    )


def _require_permission(request: Request, permission: str) -> None:
    user = _current_user_from_cookie(request)
    if not user:
        raise HTTPException(status_code=401, detail="请先登录")
    if not Storage.role_has_permission(user["role"], permission):
        raise HTTPException(status_code=403, detail=f"权限不足：需要 {permission}")


templates = _Templates()

_static_dir = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

_PUBLIC_PATHS = {"/auth/login", "/auth/register", "/auth/logout"}
_PUBLIC_PREFIXES = ("/static/", "/jobs/", "/webhooks/")


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path in _PUBLIC_PATHS or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
        return await call_next(request)
    user = _current_user_from_cookie(request)
    if not user:
        if request.method != "GET":
            return JSONResponse({"error": "未登录"}, status_code=401)
        return RedirectResponse(url="/auth/login", status_code=303)
    request.state.user_id = user["id"]
    request.state.user_role = user["role"]
    return await call_next(request)


def _storage() -> Storage:
    settings.ensure_paths()
    storage = Storage(settings.agent_db_path)
    storage.init_db()
    storage.ensure_default_account(settings.default_account_name)
    storage.ensure_admin_exists()
    return storage


def _optional_int(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    return int(raw)


def _redirect_with_flash(url: str, message: str, category: str = "success", status_code: int = 303) -> RedirectResponse:
    response = RedirectResponse(url=url, status_code=status_code)
    encoded = urllib.parse.quote(f"{category}:{message}")
    response.set_cookie(key="flash", value=encoded, max_age=5)
    return response


# ── Auth Routes ──────────────────────────────────────────────────────────────

@app.get("/auth/login", response_class=HTMLResponse)
def login_page(request: Request) -> Response:
    return templates.TemplateResponse(request, "login.html", {"title": "登录", "nav_active": "", "flash": _pop_flash(request), "mode": "login"})


@app.post("/auth/login")
async def login_action(request: Request, username: str = Form(...), password: str = Form(...)) -> RedirectResponse:
    storage = _storage()
    user_row = storage.get_user_by_username(username)
    if user_row and storage.is_user_locked(int(user_row["id"])):
        return _redirect_with_flash("/auth/login", "账户已锁定，请稍后重试", "error")
    user = storage.authenticate_user(username, password)
    if not user:
        if user_row:
            uid = int(user_row["id"])
            attempts = storage.increment_failed_attempts(uid)
            if attempts >= settings.login_max_attempts:
                lock_until = (datetime.now(timezone.utc) + timedelta(minutes=settings.login_lockout_minutes)).isoformat()
                storage.lock_user_until(uid, lock_until)
        return _redirect_with_flash("/auth/login", "用户名或密码错误", "error")
    response = RedirectResponse(url="/", status_code=303)
    _set_uid_cookie(response, int(user["id"]))
    return response


@app.get("/auth/register", response_class=HTMLResponse)
def register_page(request: Request) -> Response:
    return templates.TemplateResponse(request, "login.html", {"title": "注册", "nav_active": "", "flash": _pop_flash(request), "mode": "register"})


@app.post("/auth/register")
async def register_action(request: Request, username: str = Form(...), password: str = Form(...), display_name: str = Form("")) -> RedirectResponse:
    if settings.registration_mode == "closed":
        return _redirect_with_flash("/auth/register", "注册已关闭", "error")
    storage = _storage()
    if storage.get_user_by_username(username):
        return _redirect_with_flash("/auth/register", "用户名已存在", "error")
    if len(password) < 6:
        return _redirect_with_flash("/auth/register", "密码至少6位", "error")
    user_id = storage.create_user(username, password, display_name or username)
    response = RedirectResponse(url="/", status_code=303)
    _set_uid_cookie(response, user_id)
    return response


@app.get("/auth/logout")
def logout_action() -> RedirectResponse:
    response = RedirectResponse(url="/auth/login", status_code=303)
    response.delete_cookie("uid")
    return response


# ── User Management (admin only) ─────────────────────────────────────────────

@app.get("/users", response_class=HTMLResponse)
def users_page(request: Request) -> Response:
    _require_permission(request, "users.view")
    storage = _storage()
    users = storage.list_users()
    return templates.TemplateResponse(request, "users.html", {
        "title": "用户管理", "nav_active": "users", "flash": _pop_flash(request),
        "users": [dict(u) for u in users],
        "roles": Storage.ROLES,
        "role_display": {r: Storage.role_display_name(r) for r in Storage.ROLES},
    })


@app.post("/users/create")
async def create_user_route(
    request: Request, username: str = Form(...), password: str = Form(...),
    display_name: str = Form(""), role: str = Form("sales"),
) -> RedirectResponse:
    _require_permission(request, "users.create")
    storage = _storage()
    if storage.get_user_by_username(username):
        return _redirect_with_flash("/users", "用户名已存在", "error")
    if len(password) < 6:
        return _redirect_with_flash("/users", "密码至少6位", "error")
    storage.create_user(username, password, display_name or username, role)
    return _redirect_with_flash("/users", f"用户 {username} 已创建")


@app.post("/users/{user_id}/role")
async def update_user_role_route(request: Request, user_id: int, role: str = Form(...)) -> RedirectResponse:
    _require_permission(request, "users.edit")
    storage = _storage()
    storage.update_user_role(user_id, role)
    return _redirect_with_flash("/users", "角色已更新")


@app.post("/users/{user_id}/toggle")
async def toggle_user_active_route(request: Request, user_id: int) -> RedirectResponse:
    _require_permission(request, "users.edit")
    storage = _storage()
    user = storage.get_user(user_id)
    if user:
        storage.update_user_active(user_id, not bool(user["is_active"]))
    return _redirect_with_flash("/users", "状态已更新")


def _pop_flash(request: Request) -> Optional[tuple]:
    raw = request.cookies.get("flash")
    if not raw:
        return None
    decoded = urllib.parse.unquote(raw)
    if ":" in decoded:
        cat, msg = decoded.split(":", 1)
        return (cat, msg)
    return ("info", decoded)


# ── AI Chat (SSE streaming + conversation history) ───────────────────────────

@app.get("/chat", response_class=HTMLResponse)
def chat_page(request: Request, c: Optional[int] = None) -> Response:
    user = _current_user_from_cookie(request)
    if not user:
        return RedirectResponse(url="/auth/login", status_code=303)
    storage = _storage()
    convs = storage.list_conversations(user["id"])
    conv_list = [{"id": r["id"], "title": r["title"], "updated_at": r["updated_at"]} for r in convs]

    messages = []
    active_conv_id = c
    if active_conv_id:
        msgs = storage.list_chat_messages(active_conv_id)
        messages = [{"role": r["role"], "content": r["content"], "steps_json": r["steps_json"], "created_at": r["created_at"]} for r in msgs]

    return templates.TemplateResponse(request, "chat.html", {
        "title": "AI 助手", "nav_active": "chat", "flash": None,
        "conversations": conv_list,
        "active_conv_id": active_conv_id,
        "messages": messages,
    })


@app.post("/chat/conversations", response_class=JSONResponse)
async def create_conversation(request: Request) -> JSONResponse:
    user = _current_user_from_cookie(request)
    if not user:
        return JSONResponse({"error": "未登录"}, status_code=401)
    storage = _storage()
    conv_id = storage.create_conversation(user["id"])
    return JSONResponse({"id": conv_id, "title": "新对话"})


@app.delete("/chat/conversations/{conv_id}", response_class=JSONResponse)
async def delete_conversation_route(request: Request, conv_id: int) -> JSONResponse:
    user = _current_user_from_cookie(request)
    if not user:
        return JSONResponse({"error": "未登录"}, status_code=401)
    storage = _storage()
    owner = storage.conversation_owner(conv_id)
    if owner is not None and owner != user["id"]:
        return JSONResponse({"error": "无权删除他人对话"}, status_code=403)
    storage.delete_conversation(conv_id)
    return JSONResponse({"ok": True})


@app.post("/chat/send", response_class=JSONResponse)
async def chat_send(request: Request) -> Response:
    from starlette.responses import StreamingResponse
    import queue, threading

    user = _current_user_from_cookie(request)
    if not user:
        return JSONResponse({"error": "未登录"}, status_code=401)

    body = await request.json()
    message = body.get("message", "").strip()
    conv_id = body.get("conversation_id")

    if not message:
        return JSONResponse({"error": "消息为空"})

    storage = _storage()

    if not conv_id:
        conv_id = storage.create_conversation(user["id"], title=message[:30])
    storage.add_chat_message(conv_id, "user", message)

    title_text = message[:30]
    if len(message) > 30:
        title_text += "..."
    storage.update_conversation_title(conv_id, title_text)

    step_queue: queue.Queue = queue.Queue()

    def on_step(step_num: int, label: str, total: int):
        step_queue.put(json.dumps({"type": "step", "step": step_num, "label": label, "total": total}, ensure_ascii=False))

    def run_agent():
        from agent_app.chat_agent import CHAT_TOOLS, CHAT_SYSTEM_EXTRA, set_chat_user_context
        from agent_app.react_agent import AgentExecutor
        from agent_app.llm_client import LLMClient

        set_chat_user_context(user["id"], user["role"])

        def on_step_detail(step_data):
            step_queue.put(json.dumps({"type": "step_detail", **step_data}, ensure_ascii=False))

        try:
            llm = LLMClient(settings)
            agent = AgentExecutor(llm=llm, tools=CHAT_TOOLS, max_steps=8, on_step=on_step, on_step_detail=on_step_detail)
            result = agent.run(
                task=message,
                output_schema={"reply": "用中文回复用户的消息"},
                context=CHAT_SYSTEM_EXTRA,
            )
            reply = result.answer.get("reply", "") if result.answer else ""
            if not reply:
                for s in reversed(result.steps):
                    if s.observation and s.observation != "(empty)":
                        reply = f"查询结果：{s.observation[:500]}"
                        break
                if not reply:
                    reply = "抱歉，我无法处理这个请求。"

            steps_json = json.dumps([s.to_dict() for s in result.steps], ensure_ascii=False)
            storage2 = _storage()
            storage2.add_chat_message(conv_id, "assistant", reply, steps_json)

            step_queue.put(json.dumps({"type": "done", "reply": reply, "steps": [s.to_dict() for s in result.steps], "conversation_id": conv_id}, ensure_ascii=False))
        except Exception as exc:
            err_msg = f"处理出错：{exc}"
            storage2 = _storage()
            storage2.add_chat_message(conv_id, "assistant", err_msg)
            step_queue.put(json.dumps({"type": "error", "reply": err_msg, "conversation_id": conv_id}, ensure_ascii=False))
        finally:
            step_queue.put(None)

    thread = threading.Thread(target=run_agent, daemon=True)
    thread.start()

    def event_stream():
        yield f"data: {json.dumps({'type': 'start', 'conversation_id': conv_id})}\n\n"
        while True:
            item = step_queue.get()
            if item is None:
                break
            yield f"data: {item}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> Response:
    storage = _storage()
    stats = storage.dashboard_stats()

    return templates.TemplateResponse(request, "dashboard.html", {
        "title": "仪表板", "nav_active": "dashboard", "flash": _pop_flash(request),
        "db_path": settings.agent_db_path,
        "accounts": stats["accounts"],
        "total_campaigns": stats["total_campaigns"],
        "total_drafts": stats["total_drafts"],
        "total_approved": stats["total_approved"],
        "total_blocked": stats["total_blocked"],
        "total_replies": stats["total_replies"],
        "intent_json": json.dumps(stats["intent_agg"]),
        "angle_json": json.dumps(stats["angle_agg"]),
        "plan_json": json.dumps(stats["plan_dist"]),
    })


@app.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request) -> Response:
    _require_permission(request, "accounts.view")
    storage = _storage()
    raw = list_accounts(storage)
    accounts = [{"id": r["id"], "name": str(r["name"]), "plan_tier": str(r["plan_tier"])} for r in raw]
    return templates.TemplateResponse(request, "accounts.html", {
        "title": "账户管理", "nav_active": "accounts", "flash": _pop_flash(request),
        "accounts": accounts,
    })


@app.post("/accounts")
def create_account_route(request: Request, name: str = Form(...), plan_tier: str = Form("free")) -> RedirectResponse:
    _require_permission(request, "accounts.edit")
    storage = _storage()
    create_account(storage, name=name, plan_tier=plan_tier)
    return _redirect_with_flash("/accounts", "账户已创建")


@app.post("/accounts/{account_id}/plan")
def update_plan_route(request: Request, account_id: int, plan_tier: str = Form(...)) -> RedirectResponse:
    _require_permission(request, "accounts.edit")
    storage = _storage()
    set_account_plan(storage, account_id=account_id, plan_tier=plan_tier)
    return _redirect_with_flash("/accounts", "套餐已更新")


@app.get("/leads", response_class=HTMLResponse)
def leads_list_page(request: Request) -> Response:
    storage = _storage()
    q = request.query_params.get("q", "").strip()
    page = int(request.query_params.get("page", "1"))
    per_page = 50
    offset = (page - 1) * per_page

    total = storage.count_leads_filtered(q)
    rows = storage.list_leads_paged(offset=offset, limit=per_page, search=q)

    suppressed_ids = {int(r["lead_id"]) for r in storage.list_suppressed_leads()}
    leads = []
    has_email_count = 0
    has_phone_count = 0
    for r in rows:
        email_val = str(r["email"] or "").strip()
        phone_val = str(r["phone"] or "").strip()
        if email_val:
            has_email_count += 1
        if phone_val:
            has_phone_count += 1
        leads.append({
            "id": r["id"], "company": r["company"],
            "website": r["website"] or "", "industry": r["industry"] or "",
            "pain_point": r["pain_point"] or "", "notes": r["notes"] or "",
            "contact_name": r["contact_name"] or "", "contact_title": r["contact_title"] or "",
            "email": email_val, "phone": phone_val,
            "linkedin": r["linkedin"] or "", "twitter": r["twitter"] or "",
            "country": r["country"] or "", "city": r["city"] or "",
            "employee_size": r["employee_size"] or "", "business_model": r["business_model"] or "",
            "revenue": r["revenue"] or "", "source": r["source"] or "",
            "is_suppressed": int(r["id"]) in suppressed_ids,
        })

    total_pages = max(1, (total + per_page - 1) // per_page)
    suppressed_total = len(suppressed_ids)

    return templates.TemplateResponse(request, "leads_list.html", {
        "title": "线索库", "nav_active": "leads", "flash": _pop_flash(request),
        "leads": leads, "total": total, "query": q,
        "page": page, "total_pages": total_pages,
        "suppressed_total": suppressed_total,
        "has_email_count": has_email_count, "has_phone_count": has_phone_count,
    })


@app.post("/leads/delete")
def delete_lead_route(request: Request, id: int = Form(...)) -> RedirectResponse:
    _require_permission(request, "leads.delete")
    storage = _storage()
    storage.delete_lead(id)
    return _redirect_with_flash("/leads", "线索已删除")


@app.get("/leads/import", response_class=HTMLResponse)
def leads_import_page(request: Request) -> Response:
    return templates.TemplateResponse(request, "leads_import.html", {
        "title": "导入线索", "nav_active": "leads_import", "flash": _pop_flash(request),
    })


@app.post("/leads/import", response_class=HTMLResponse)
async def leads_import_route(request: Request, csv_file: UploadFile = File(...)) -> Response:
    _require_permission(request, "leads.import")
    storage = _storage()
    try:
        csv_bytes = await csv_file.read()
        inserted, skipped = import_leads_from_bytes_dedup(storage, csv_bytes=csv_bytes)
    except Exception as exc:
        return _redirect_with_flash("/leads/import", f"CSV 导入失败: {exc}", "error")

    recent_leads = []
    if inserted > 0:
        all_leads = storage.list_leads()
        recent_leads = [
            {"company": str(r["company"]), "website": str(r["website"] or ""),
             "industry": str(r["industry"] or ""), "pain_point": str(r["pain_point"] or ""),
             "notes": str(r["notes"] or ""), "contact_name": str(r["contact_name"] or ""),
             "contact_title": str(r["contact_title"] or ""), "email": str(r["email"] or ""),
             "phone": str(r["phone"] or ""), "country": str(r["country"] or ""),
             "city": str(r["city"] or ""), "employee_size": str(r["employee_size"] or ""),
             "business_model": str(r["business_model"] or ""),
            }
            for r in all_leads[-inserted:]
        ]

    return templates.TemplateResponse(request, "leads_import_result.html", {
        "title": "导入结果", "nav_active": "leads", "flash": None,
        "inserted": inserted, "skipped": skipped, "source_label": "CSV 文件导入",
        "leads": recent_leads, "total_submitted": inserted + skipped,
    })


def _run_doc_extract_background(job_id: int, file_data: list[tuple[bytes, str]], filenames: str) -> None:
    """Background: extract leads from uploaded documents."""
    from agent_app.lead_extraction import extract_text_from_files, extract_leads_from_text
    from agent_app.config import settings as _s

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")
        storage.update_job_step(job_id, 1, "📄 解析文件内容", 3)
        combined_text = extract_text_from_files(file_data)
        if not combined_text.strip():
            storage.update_job_status(job_id, "failed", error="未能从文件中提取到文本内容")
            return
        storage.update_job_step(job_id, 2, "🤖 AI 提取线索信息", 3)
        leads = extract_leads_from_text(_s, combined_text, source_label="文档解析")
        storage.update_job_step(job_id, 3, "✅ 提取完成", 3)
        storage.update_job_status(job_id, "completed", result={
            "leads": [l.model_dump() for l in leads],
            "source_label": f"文档解析 ({filenames})",
        })
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.post("/leads/import/document", response_class=HTMLResponse)
async def leads_import_document(
    request: Request,
    files: list[UploadFile] = File(...),
    background_tasks: BackgroundTasks = None,
) -> Response:
    try:
        file_data = [(await f.read(), f.filename or "unknown.txt") for f in files]
    except Exception as exc:
        return _redirect_with_flash("/leads/import", f"文件读取失败: {exc}", "error")

    filenames = ", ".join(f.filename or "unknown" for f in files)
    storage = _storage()
    job_id = storage.create_job("leads_doc_extract", {"filenames": filenames})

    if background_tasks:
        background_tasks.add_task(_run_doc_extract_background, job_id, file_data, filenames)

    response = RedirectResponse(url=f"/leads/import?job={job_id}&tab=document", status_code=303)
    encoded = urllib.parse.quote("success:🤖 正在解析文档，完成后自动跳转预览")
    response.set_cookie(key="flash", value=encoded, max_age=10)
    return response


def _run_search_extract_background(job_id: int, mode: str, keyword: str, max_results: int, urls: str) -> None:
    """Background: search/crawl and extract leads."""
    import asyncio
    from agent_app.lead_extraction import crawl_urls_and_extract, extract_leads_from_text, search_ddg
    from agent_app.config import settings as _s

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")
        source_label = ""

        if mode == "urls":
            url_list = [u.strip() for u in urls.splitlines() if u.strip()]
            storage.update_job_step(job_id, 1, f"🌐 抓取 {len(url_list)} 个网页", 3)
            combined_text = asyncio.run(crawl_urls_and_extract(url_list))
            source_label = f"URL 爬取 ({len(url_list)} 个网址)"
        else:
            storage.update_job_step(job_id, 1, f"🔍 搜索「{keyword}」", 4)
            results = asyncio.run(search_ddg(keyword, max_results=max_results))
            if not results:
                storage.update_job_status(job_id, "failed", error="搜索无结果，请尝试其他关键词")
                return
            url_list = [r["href"] for r in results if r.get("href")]
            storage.update_job_step(job_id, 2, f"🌐 抓取 {len(url_list)} 个网页", 4)
            combined_text = asyncio.run(crawl_urls_and_extract(url_list))
            source_label = f"搜索: {keyword} ({len(url_list)} 个结果)"

        if not combined_text.strip():
            storage.update_job_status(job_id, "failed", error="未能从网页中提取到文本内容")
            return

        storage.update_job_step(job_id, 3, "🤖 AI 分析并提取线索", 4)
        leads = extract_leads_from_text(_s, combined_text, source_label=source_label)
        storage.update_job_step(job_id, 4, "✅ 提取完成", 4)
        storage.update_job_status(job_id, "completed", result={
            "leads": [l.model_dump() for l in leads],
            "source_label": source_label,
        })
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.post("/leads/import/search", response_class=HTMLResponse)
async def leads_import_search(
    request: Request,
    background_tasks: BackgroundTasks = None,
) -> Response:
    form = await request.form()
    mode = str(form.get("mode", "keyword"))
    keyword = str(form.get("keyword", "")).strip()
    max_results = int(form.get("max_results", 10))
    urls = str(form.get("urls", "")).strip()

    if mode == "urls":
        url_list = [u.strip() for u in urls.splitlines() if u.strip()]
        if not url_list:
            return _redirect_with_flash("/leads/import", "请输入至少一个 URL", "error")
    else:
        if not keyword:
            return _redirect_with_flash("/leads/import", "请输入搜索关键词", "error")

    storage = _storage()
    job_id = storage.create_job("leads_search_extract", {"mode": mode, "keyword": keyword})

    if background_tasks:
        background_tasks.add_task(_run_search_extract_background, job_id, mode, keyword, max_results, urls)

    response = RedirectResponse(url=f"/leads/import?job={job_id}&tab=search", status_code=303)
    encoded = urllib.parse.quote("success:🔍 正在搜索并解析，完成后自动跳转预览")
    response.set_cookie(key="flash", value=encoded, max_age=10)
    return response


@app.get("/leads/import/result/{job_id}", response_class=HTMLResponse)
def leads_import_job_result(request: Request, job_id: int) -> Response:
    """Render the leads preview from a completed background job."""
    storage = _storage()
    job = storage.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job["status"] != "completed":
        raise HTTPException(status_code=400, detail="任务未完成")
    result = json.loads(job["result_json"]) if job["result_json"] else {}
    return templates.TemplateResponse(request, "leads_preview.html", {
        "title": "预览线索", "nav_active": "leads", "flash": None,
        "leads": result.get("leads", []),
        "source_label": result.get("source_label", ""),
    })


@app.post("/leads/import/confirm")
async def leads_import_confirm(request: Request) -> RedirectResponse:
    from agent_app.schemas import Lead

    form = await request.form()
    total = int(form.get("total", "0"))
    source_label = str(form.get("source_label", ""))

    leads: list[Lead] = []
    for i in range(total):
        if form.get(f"delete_{i}") == "1":
            continue
        company = str(form.get(f"company_{i}", "")).strip()
        if not company:
            continue
        leads.append(Lead(
            company=company,
            website=str(form.get(f"website_{i}", "")).strip(),
            industry=str(form.get(f"industry_{i}", "")).strip(),
            pain_point=str(form.get(f"pain_point_{i}", "")).strip(),
            notes=str(form.get(f"notes_{i}", "")).strip(),
            contact_name=str(form.get(f"contact_name_{i}", "")).strip(),
            contact_title=str(form.get(f"contact_title_{i}", "")).strip(),
            email=str(form.get(f"email_{i}", "")).strip(),
            phone=str(form.get(f"phone_{i}", "")).strip(),
            linkedin=str(form.get(f"linkedin_{i}", "")).strip(),
            twitter=str(form.get(f"twitter_{i}", "")).strip(),
            country=str(form.get(f"country_{i}", "")).strip(),
            city=str(form.get(f"city_{i}", "")).strip(),
            address=str(form.get(f"address_{i}", "")).strip(),
            employee_size=str(form.get(f"employee_size_{i}", "")).strip(),
            revenue=str(form.get(f"revenue_{i}", "")).strip(),
            business_model=str(form.get(f"business_model_{i}", "")).strip(),
            founding_year=str(form.get(f"founding_year_{i}", "")).strip(),
            source="doc_extract" if "文档" in source_label else "search_extract" if "搜索" in source_label or "URL" in source_label else "import",
        ))

    if not leads:
        return _redirect_with_flash("/leads/import", "没有可入库的线索", "warning")

    storage = _storage()
    inserted, skipped = storage.insert_leads_dedup(leads)
    return templates.TemplateResponse(request, "leads_import_result.html", {
        "title": "导入结果", "nav_active": "leads", "flash": None,
        "inserted": inserted, "skipped": skipped,
        "source_label": source_label,
        "leads": [l.model_dump() for l in leads],
        "total_submitted": len(leads) + (total - len(leads)),
    })


@app.get("/campaigns", response_class=HTMLResponse)
def campaigns_page(request: Request, account_id: Optional[int] = None) -> Response:
    storage = _storage()
    raw = list_campaigns(storage, account_id=account_id)
    campaigns = []
    for c in raw:
        cid = int(c["id"])
        drafts = storage.list_drafts(cid)
        total_d = len(drafts)
        approved_d = sum(1 for d in drafts if str(d["status"]) == "approved")
        blocked_d = sum(1 for d in drafts if str(d["status"]) == "blocked")
        lead_count = storage.count_campaign_leads(cid)
        status = str(c["status"]) if "status" in c.keys() else "planning"
        campaigns.append({
            "id": cid, "name": str(c["name"]), "offer": str(c["offer"]),
            "tone": str(c["tone"]), "goal": str(c["goal"]), "status": status,
            "created_at": str(c["created_at"] or "")[:10],
            "lead_count": lead_count if lead_count else "全部",
            "draft_total": total_d, "draft_approved": approved_d, "draft_blocked": blocked_d,
            "draft_pending": total_d - approved_d - blocked_d,
        })
    lead_total = storage.count_leads()
    return templates.TemplateResponse(request, "campaigns.html", {
        "title": "营销活动", "nav_active": "campaigns", "flash": _pop_flash(request),
        "campaigns": campaigns, "lead_total": lead_total,
    })


def _run_plan_background(job_id: int, campaign_id: int, name: str, offer: str, tone: str, goal: str, resolved_account_id: Optional[int]) -> None:
    """后台任务：规划活动策略（活动记录已在路由中创建）"""
    from agent_app.config import settings as _settings
    from agent_app.billing import BillingGuard
    from agent_app.llm_client import LLMClient
    from agent_app.planner import Planner
    from agent_app.schemas import Campaign, Lead, StrategyPlan

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")
        storage.update_job_step(job_id, 1, "📊 加载线索数据", 3)

        llm = LLMClient(_settings)
        planner = Planner(llm)

        leads_rows = storage.list_leads()
        if not leads_rows:
            raise RuntimeError("No leads found. Import leads first.")

        campaign = Campaign(name=name, offer=offer, tone=tone, goal=goal, account_id=resolved_account_id)
        leads = [
            Lead(
                id=int(r["id"]),
                company=str(r["company"]),
                website=str(r["website"] or ""),
                industry=str(r["industry"] or ""),
                pain_point=str(r["pain_point"] or ""),
                notes=str(r["notes"] or ""),
            )
            for r in leads_rows
        ]

        storage.update_job_step(job_id, 2, f"🧠 AI 为 {len(leads)} 条线索规划策略", 3)
        plan, token_in, token_out = planner.build_strategy(campaign, leads)
        storage.insert_plan(campaign_id, plan.model_dump_json())

        if resolved_account_id is not None:
            billing = BillingGuard(_settings, storage)
            storage.update_usage(resolved_account_id, billing.month_key(), 0, token_in, token_out)

        storage.update_job_step(job_id, 3, "✅ 策略规划完成", 3)

        storage.update_job_status(job_id, "completed", result={
            "campaign_id": campaign_id,
        })
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.post("/campaigns")
async def create_campaign_route(
    request: Request,
    name: str = Form(...),
    offer: str = Form(...),
    tone: str = Form("professional"),
    goal: str = Form("book discovery call"),
    account_id: Optional[str] = Form(None),
    lead_ids: str = Form(""),
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    _require_permission(request, "campaigns.create")
    storage = _storage()
    resolved_account_id = _optional_int(account_id)

    # 预检查（不调用LLM）
    leads_rows = storage.list_leads()
    if not leads_rows:
        return _redirect_with_flash("/campaigns", "请先导入线索", "warning")

    # 先创建活动记录
    from agent_app.schemas import Campaign
    campaign = Campaign(name=name, offer=offer, tone=tone, goal=goal, account_id=resolved_account_id)
    campaign_id = storage.insert_campaign(campaign, account_id=resolved_account_id)

    selected_lead_ids = [int(x) for x in lead_ids.split(",") if x.strip().isdigit()]
    if selected_lead_ids:
        storage.link_leads_to_campaign(campaign_id, selected_lead_ids)
    else:
        all_leads = storage.list_leads()
        storage.link_leads_to_campaign(campaign_id, [int(r["id"]) for r in all_leads])

    # 创建Job记录
    job_id = storage.create_job("campaign_plan", {
        "campaign_id": campaign_id,
        "account_id": resolved_account_id,
        "name": name,
        "offer": offer,
        "tone": tone,
        "goal": goal,
    })

    if background_tasks:
        background_tasks.add_task(_run_plan_background, job_id, campaign_id, name, offer, tone, goal, resolved_account_id)

    # 重定向到drafts页，带job_id用于轮询
    response = RedirectResponse(url=f"/campaigns/{campaign_id}/drafts?job={job_id}", status_code=303)
    encoded = urllib.parse.quote("success:🧠 正在规划中，完成后自动跳转")
    response.set_cookie(key="flash", value=encoded, max_age=10)
    return response


def _run_generate_background(job_id: int, campaign_id: int, mode: str, account_id: Optional[int]) -> None:
    """后台任务：生成草稿"""
    from agent_app.services import generate_drafts as _generate_drafts
    from agent_app.config import settings as _settings

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")

        drafts, resolved_account_id = _generate_drafts(storage, _settings, campaign_id=campaign_id, mode=mode, account_id=account_id)

        storage.update_job_status(job_id, "completed", result={
            "draft_count": len(drafts),
            "campaign_id": campaign_id,
        })
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.post("/campaigns/{campaign_id}/generate")
async def generate_route(
    request: Request,
    campaign_id: int,
    mode: str = Form("review"),
    account_id: Optional[str] = Form(None),
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    _require_permission(request, "campaigns.generate")
    storage = _storage()
    resolved_account_id = _optional_int(account_id) if account_id else None

    # 预验证（提前失败，避免等半天才发现）
    try:
        from agent_app.services import resolve_account_id, BillingGuard

        resolved_account_id = resolve_account_id(storage, settings, resolved_account_id)
        billing = BillingGuard(settings, storage)

        leads_rows = storage.list_leads()
        if not leads_rows:
            return _redirect_with_flash(f"/campaigns/{campaign_id}/drafts", "没有线索，请先导入", "warning")

        plan_json = storage.latest_plan_json(campaign_id)
        if not plan_json:
            return _redirect_with_flash(f"/campaigns/{campaign_id}/drafts", "请先规划活动", "warning")

        billing.assert_can_generate(resolved_account_id, len(leads_rows))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 创建Job记录
    job_id = storage.create_job("campaign_generate", {
        "campaign_id": campaign_id,
        "mode": mode,
        "account_id": resolved_account_id,
    })

    if background_tasks:
        background_tasks.add_task(_run_generate_background, job_id, campaign_id, mode, resolved_account_id)

    # 重定向到drafts页，带job_id用于轮询
    response = RedirectResponse(url=f"/campaigns/{campaign_id}/drafts?job={job_id}", status_code=303)
    encoded = urllib.parse.quote("success:📝 草稿正在生成中，完成后会自动更新")
    response.set_cookie(key="flash", value=encoded, max_age=10)
    return response


@app.get("/campaigns/{campaign_id}/drafts", response_class=HTMLResponse)
def drafts_page(request: Request, campaign_id: int) -> Response:
    storage = _storage()
    campaign = storage.get_campaign(campaign_id)
    campaign_name = str(campaign["name"]) if campaign else f"活动 {campaign_id}"
    raw = list_drafts(storage, campaign_id=campaign_id)
    approved_cnt = sum(1 for r in raw if str(r["status"]) == "approved")
    blocked_cnt = sum(1 for r in raw if str(r["status"]) == "blocked")
    pending_cnt = len(raw) - approved_cnt - blocked_cnt
    drafts = [
        {
            "id": r["id"],
            "company": str(r["company"]),
            "subject": str(r["subject"])[:60],
            "variant": str(r["variant"]),
            "status": str(r["status"]),
            "strategy_angle": str(r["strategy_angle"]),
        }
        for r in raw
    ]
    has_plan = storage.latest_plan_json(campaign_id) is not None
    return templates.TemplateResponse(request, "drafts.html", {
        "title": f"草稿 - {campaign_name}", "nav_active": "campaigns",
        "flash": _pop_flash(request), "campaign_id": campaign_id,
        "campaign_name": campaign_name, "drafts": drafts,
        "approved_cnt": approved_cnt, "blocked_cnt": blocked_cnt, "pending_cnt": pending_cnt,
        "has_plan": has_plan,
    })


@app.get("/drafts/{draft_id}", response_class=HTMLResponse)
def draft_detail(request: Request, draft_id: int) -> Response:
    storage = _storage()
    row = storage.get_draft(draft_id)
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found")
    draft = {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "lead_id": row["lead_id"],
        "company": str(row["company"]),
        "subject": str(row["subject"]),
        "first_touch": str(row["first_touch"]),
        "follow_up_1": str(row["follow_up_1"]),
        "follow_up_2": str(row["follow_up_2"]),
        "status": str(row["status"]),
        "strategy_angle": str(row["strategy_angle"]),
        "variant": str(row["variant"]),
        "risk_flags": str(row["risk_flags"] or ""),
    }
    lead = storage.get_lead(int(row["lead_id"]))
    lead_info = dict(lead) if lead else None
    audit_logs = storage.list_draft_audit_logs(draft_id)
    audit_list = []
    for al in audit_logs:
        user_row = storage.get_user(int(al["user_id"])) if al["user_id"] else None
        audit_list.append({
            "action": al["action"], "comment": al["comment"] or "",
            "created_at": str(al["created_at"])[:16],
            "user_name": user_row["display_name"] if user_row else "系统",
        })
    return templates.TemplateResponse(request, "draft_detail.html", {
        "title": f"草稿 - {draft['company']}", "nav_active": "campaigns",
        "flash": _pop_flash(request), "draft": draft, "lead": lead_info, "audit_logs": audit_list,
    })


@app.post("/drafts/{draft_id}/status")
def update_draft_status_route(request: Request, draft_id: int, status: str = Form(...)) -> RedirectResponse:
    _require_permission(request, "drafts.approve" if status in ("approved", "blocked") else "drafts.edit")
    if status not in ("approved", "blocked", "draft"):
        raise HTTPException(status_code=400, detail="Invalid status")
    storage = _storage()
    row = storage.get_draft(draft_id)
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found")
    storage.update_draft_status(draft_id, status)
    user = _current_user_from_cookie(request)
    storage.insert_draft_audit_log(draft_id, user["id"] if user else None, f"status→{status}")
    return _redirect_with_flash(f"/drafts/{draft_id}", "状态已更新")


@app.post("/drafts/{draft_id}/edit")
def update_draft_content_route(
    request: Request,
    draft_id: int,
    subject: str = Form(...),
    first_touch: str = Form(...),
    follow_up_1: str = Form(""),
    follow_up_2: str = Form(""),
) -> RedirectResponse:
    _require_permission(request, "drafts.edit")
    storage = _storage()
    row = storage.get_draft(draft_id)
    if not row:
        raise HTTPException(status_code=404, detail="Draft not found")
    storage.update_draft_content(draft_id, subject, first_touch, follow_up_1, follow_up_2)
    return _redirect_with_flash(f"/drafts/{draft_id}", "内容已保存")


@app.post("/campaigns/{campaign_id}/approve-all")
def approve_all_drafts_route(request: Request, campaign_id: int) -> RedirectResponse:
    _require_permission(request, "drafts.approve")
    storage = _storage()
    rows = storage.list_drafts(campaign_id)
    if not rows:
        raise HTTPException(status_code=404, detail="No drafts found")
    user = _current_user_from_cookie(request)
    uid = user["id"] if user else None
    for row in rows:
        if str(row["status"]) != "approved":
            storage.update_draft_status(int(row["id"]), "approved")
            storage.insert_draft_audit_log(int(row["id"]), uid, "status→approved (batch)")
    return _redirect_with_flash(f"/campaigns/{campaign_id}/drafts", "全部草稿已审批")


@app.get("/campaigns/{campaign_id}/export")
def export_route(campaign_id: int) -> Response:
    storage = _storage()

    rows = list_drafts(storage, campaign_id=campaign_id)
    if not rows:
        raise HTTPException(status_code=404, detail="No drafts found")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["company", "subject", "first_touch", "follow_up_1", "follow_up_2", "status", "strategy_angle", "variant", "ab_test_id"])
    for r in rows:
        writer.writerow(
            [
                r["company"],
                r["subject"],
                r["first_touch"],
                r["follow_up_1"],
                r["follow_up_2"],
                r["status"],
                r["strategy_angle"],
                r["variant"],
                r["ab_test_id"],
            ]
        )

    content = buf.getvalue()
    headers = {"Content-Disposition": f"attachment; filename=campaign-{campaign_id}-drafts.csv"}
    return Response(content=content, media_type="text/csv", headers=headers)


@app.post("/campaigns/{campaign_id}/replies/import")
async def import_replies_route(campaign_id: int, csv_file: UploadFile = File(...)) -> RedirectResponse:
    storage = _storage()
    try:
        csv_bytes = await csv_file.read()
        import_replies_from_bytes(storage, campaign_id=campaign_id, csv_bytes=csv_bytes)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _redirect_with_flash(f"/campaigns/{campaign_id}/reply-stats", "回复已导入")


def _run_classify_background(job_id: int, campaign_id: int, model: str) -> None:
    """后台任务：分类回复"""
    import asyncio
    from agent_app.services import classify_replies as _classify_replies
    from agent_app.config import settings as _settings

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")

        loop = asyncio.new_event_loop()
        try:
            result = loop.run_in_executor(
                None,
                lambda: _classify_replies(storage, _settings, campaign_id=campaign_id, model=model),
            )
            loop.run_until_complete(result)
        finally:
            loop.close()

        storage.update_job_status(job_id, "completed", result={"campaign_id": campaign_id})
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.post("/campaigns/{campaign_id}/replies/classify")
async def classify_replies_route(
    campaign_id: int,
    model: str = Form("rules"),
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    storage = _storage()

    # 创建Job记录
    job_id = storage.create_job("replies_classify", {
        "campaign_id": campaign_id,
        "model": model,
    })

    if background_tasks:
        background_tasks.add_task(_run_classify_background, job_id, campaign_id, model)

    # 重定向到reply-stats页，带job_id用于轮询
    response = RedirectResponse(url=f"/campaigns/{campaign_id}/reply-stats?job={job_id}", status_code=303)
    encoded = urllib.parse.quote("success:🔄 正在分类回复中，完成后自动更新")
    response.set_cookie(key="flash", value=encoded, max_age=10)
    return response


@app.get("/campaigns/{campaign_id}/reply-stats", response_class=HTMLResponse)
def reply_stats_page(request: Request, campaign_id: int) -> Response:
    storage = _storage()
    raw = reply_stats(storage, campaign_id=campaign_id)
    stats = [{"intent": str(r["intent"]), "variant": str(r["variant"]), "total": r["total"]} for r in raw]
    return templates.TemplateResponse(request, "reply_stats.html", {
        "title": f"活动 {campaign_id} 回复统计", "nav_active": "campaigns",
        "flash": _pop_flash(request), "campaign_id": campaign_id, "stats": stats,
    })


@app.get("/campaigns/{campaign_id}/reply-actions", response_class=HTMLResponse)
def reply_actions_page(request: Request, campaign_id: int) -> Response:
    storage = _storage()
    actions = storage.list_reply_actions(campaign_id)
    actions_data = [
        {
            "id": a["id"], "reply_id": a["reply_id"],
            "company": a["company"] or f"Lead #{a['lead_id']}",
            "intent": a["intent"], "action": a["action"],
            "suggested_reply": a["suggested_reply"], "reason": a["reason"],
            "is_executed": bool(a["is_executed"]), "created_at": a["created_at"],
        }
        for a in actions
    ]
    return templates.TemplateResponse(request, "reply_actions.html", {
        "title": f"活动 {campaign_id} 回复处理", "nav_active": "campaigns",
        "flash": _pop_flash(request), "campaign_id": campaign_id, "actions": actions_data,
    })


@app.post("/reply-actions/{action_id}/execute")
def execute_reply_action(action_id: int) -> RedirectResponse:
    storage = _storage()
    storage.mark_reply_action_executed(action_id)
    actions = storage.conn.execute("SELECT campaign_id FROM reply_actions WHERE id = ?", (action_id,)).fetchone()
    redirect_url = f"/campaigns/{actions['campaign_id']}/reply-actions" if actions else "/campaigns"
    return _redirect_with_flash(redirect_url, "操作已执行")


@app.get("/stats", response_class=HTMLResponse)
def usage_stats_page(request: Request, account_id: Optional[int] = None) -> Response:
    storage = _storage()
    resolved_account_id, month, usage, plan, limit = stats_snapshot(storage, settings, account_id=account_id)
    return templates.TemplateResponse(request, "stats.html", {
        "title": "用量统计", "nav_active": "stats", "flash": _pop_flash(request),
        "account_id": resolved_account_id, "plan": plan, "limit": limit,
        "month": month, "usage": usage,
    })


def _run_auto_process_background(job_id: int, campaign_id: int) -> None:
    """后台任务：自动处理回复"""
    import asyncio
    from agent_app.services import auto_process_replies as _auto_process_replies
    from agent_app.config import settings as _settings

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")

        loop = asyncio.new_event_loop()
        try:
            result = loop.run_in_executor(
                None,
                lambda: _auto_process_replies(storage, _settings, campaign_id=campaign_id),
            )
            actions = loop.run_until_complete(result)
        finally:
            loop.close()

        storage.update_job_status(job_id, "completed", result={
            "campaign_id": campaign_id,
            "actions_count": len(actions) if actions else 0,
        })
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.post("/campaigns/{campaign_id}/replies/auto-process")
async def auto_process_replies_route(
    campaign_id: int,
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    storage = _storage()

    # 创建Job记录
    job_id = storage.create_job("replies_auto_process", {
        "campaign_id": campaign_id,
    })

    if background_tasks:
        background_tasks.add_task(_run_auto_process_background, job_id, campaign_id)

    # 重定向到reply-stats页，带job_id用于轮询
    response = RedirectResponse(url=f"/campaigns/{campaign_id}/reply-stats?job={job_id}", status_code=303)
    encoded = urllib.parse.quote("success:🤖 正在处理回复中，完成后自动更新")
    response.set_cookie(key="flash", value=encoded, max_age=10)
    return response




def _run_insight_background_v2(job_id: int, campaign_id: int) -> None:
    """Background task: generate campaign insights."""
    from agent_app.config import settings as _settings

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")
        data = campaign_insights(storage, _settings, campaign_id=campaign_id)
        storage.update_job_status(job_id, "completed", result={
            "campaign_id": campaign_id,
            "performance": data.get("performance", {}),
            "insight": data.get("insight", ""),
        })
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.get("/campaigns/{campaign_id}/performance", response_class=HTMLResponse)
async def campaign_performance_page(request: Request, campaign_id: int, job_id: Optional[int] = None) -> Response:
    storage = _storage()

    if job_id is not None:
        job = storage.get_job(job_id)
        if job and job["status"] == "completed":
            result = json.loads(job["result_json"]) if job["result_json"] else {}
            return templates.TemplateResponse(request, "campaign_performance.html", {
                "title": f"活动 {campaign_id} 效果分析", "nav_active": "campaigns",
                "flash": _pop_flash(request), "campaign_id": campaign_id,
                "performance": result.get("performance", {}),
                "insight": result.get("insight", ""),
                "job_id": job_id,
            })
        elif job and job["status"] == "failed":
            return templates.TemplateResponse(request, "campaign_performance.html", {
                "title": f"活动 {campaign_id} 效果分析", "nav_active": "campaigns",
                "flash": ("error", job["error_message"] or "分析失败"),
                "campaign_id": campaign_id,
                "performance": {}, "insight": "", "job_id": None,
            })
        else:
            return templates.TemplateResponse(request, "campaign_performance.html", {
                "title": f"活动 {campaign_id} 效果分析", "nav_active": "campaigns",
                "flash": _pop_flash(request), "campaign_id": campaign_id,
                "performance": {}, "insight": "", "job_id": job_id,
            })

    return templates.TemplateResponse(request, "campaign_performance.html", {
        "title": f"活动 {campaign_id} 效果分析", "nav_active": "campaigns",
        "flash": _pop_flash(request), "campaign_id": campaign_id,
        "performance": {}, "insight": "", "job_id": None,
        "needs_generate": True,
    })


@app.post("/campaigns/{campaign_id}/performance/generate")
async def campaign_performance_generate(
    request: Request,
    campaign_id: int,
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    storage = _storage()
    job_id = storage.create_job("campaign_insight", {"campaign_id": campaign_id})
    if background_tasks:
        background_tasks.add_task(_run_insight_background_v2, job_id, campaign_id)
    response = RedirectResponse(url=f"/campaigns/{campaign_id}/performance?job_id={job_id}", status_code=303)
    encoded = urllib.parse.quote("success:📊 正在生成分析报告，完成后自动更新")
    response.set_cookie(key="flash", value=encoded, max_age=10)
    return response


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request, stripe_signature: Optional[str] = Header(default=None, alias="Stripe-Signature")) -> JSONResponse:
    if not stripe_signature:
        raise HTTPException(status_code=400, detail="Missing Stripe-Signature header")

    payload = await request.body()
    storage = _storage()
    try:
        status = process_stripe_webhook_event(storage, settings, payload=payload, signature=stripe_signature)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return JSONResponse({"ok": True, "status": status})


# ── Signals / Intelligence ─────────────────────────────────────────────────

@app.get("/signals", response_class=HTMLResponse)
def signals_page(request: Request) -> Response:
    storage = _storage()
    targets = storage.list_signal_targets()
    alerts = storage.list_signal_alerts(limit=200)
    hot_count = sum(1 for a in alerts if str(a["priority"]) == "hot")
    unread_count = sum(1 for a in alerts if not a["is_read"])

    # Check for scan_job query param for polling status
    scan_job_id = request.query_params.get("scan_job")

    # Parse keywords JSON
    targets_data = []
    for t in targets:
        import json
        targets_data.append({
            "id": t["id"],
            "name": t["name"],
            "type": t["type"],
            "keywords": json.loads(t["keywords"]) if t["keywords"] else [],
            "last_checked": t["last_checked"],
            "is_active": bool(t["is_active"]),
        })

    # Parse alerts
    alerts_data = []
    for a in alerts:
        alerts_data.append({
            "id": a["id"],
            "target_id": a["target_id"],
            "target_name": a["target_name"],
            "signal_type": a["signal_type"],
            "title": a["title"],
            "summary": a["summary"],
            "source_url": a["source_url"],
            "source_label": a["source_label"],
            "priority": a["priority"],
            "is_read": bool(a["is_read"]),
            "created_at": a["created_at"],
        })

    return templates.TemplateResponse(request, "signals.html", {
        "title": "情报监控", "nav_active": "signals",
        "flash": _pop_flash(request),
        "targets": targets_data, "alerts": alerts_data,
        "hot_count": hot_count, "unread_count": unread_count,
        "scan_job_id": scan_job_id,
    })


@app.post("/signals/targets/add")
def add_signal_target(request: Request, name: str = Form(...), type: str = Form("competitor"), keywords: str = Form("")) -> RedirectResponse:
    _require_permission(request, "signals.manage")
    from agent_app.schemas import SignalTarget
    import json

    kw_list = [k.strip() for k in keywords.strip().splitlines() if k.strip()]
    target = SignalTarget(name=name.strip(), type=type, keywords=kw_list)
    storage = _storage()
    storage.insert_signal_target(target)
    return _redirect_with_flash("/signals", f"已添加监控目标「{name}」")


@app.post("/signals/targets/delete")
def delete_signal_target(request: Request, id: int = Form(...)) -> RedirectResponse:
    _require_permission(request, "signals.manage")
    storage = _storage()
    storage.delete_signal_target(id)
    return _redirect_with_flash("/signals", "监控目标已删除")


def _run_signal_scan_background(job_id: int, target_ids: list[int] = None) -> None:
    """Background task: scan signals for selected or all targets."""
    import asyncio
    import json
    from datetime import datetime, timezone
    from agent_app.schemas import SignalTarget
    from agent_app.signals import check_all_signals

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")
        storage.update_job_step(job_id, 1, "📋 加载监控目标", 3)

        rows = storage.list_signal_targets()
        all_targets = [
            SignalTarget(
                id=int(t["id"]), name=t["name"], type=t["type"],
                keywords=json.loads(t["keywords"]) if t["keywords"] else [],
                is_active=bool(t["is_active"]), last_checked=t["last_checked"],
            )
            for t in rows
        ]

        if target_ids:
            targets = [t for t in all_targets if t.id in target_ids]
        else:
            targets = all_targets

        if not targets:
            storage.update_job_status(job_id, "completed", result={
                "count": 0, "summary": [], "message": "没有可扫描的目标",
            })
            return

        target_names = [t.name for t in targets]
        storage.update_job_step(job_id, 2, f"🔍 搜索+分析 {', '.join(target_names[:3])}{'...' if len(target_names) > 3 else ''}", 3)

        alerts = asyncio.run(check_all_signals(targets))
        if alerts:
            storage.insert_signal_alerts(alerts)

        now = datetime.now(timezone.utc).isoformat()
        for t in targets:
            storage.update_signal_target_checked(t.id, now)

        summary = []
        for t in targets:
            t_alerts = [a for a in alerts if a.target_name == t.name]
            hot = sum(1 for a in t_alerts if a.priority == "hot")
            warm = sum(1 for a in t_alerts if a.priority == "warm")
            summary.append({
                "name": t.name, "type": t.type,
                "total": len(t_alerts), "hot": hot, "warm": warm,
            })

        storage.update_job_step(job_id, 3, f"✅ 发现 {len(alerts)} 条信号", 3)
        storage.update_job_status(job_id, "completed", result={
            "count": len(alerts),
            "summary": summary,
            "target_names": target_names,
        })
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.post("/signals/refresh")
async def refresh_signals(request: Request, background_tasks: BackgroundTasks) -> RedirectResponse:
    form = await request.form()
    target_ids_raw = form.get("target_ids", "")
    storage = _storage()
    rows = storage.list_signal_targets()

    if not rows:
        return _redirect_with_flash("/signals", "请先添加监控目标", "warning")

    selected_ids = [int(x) for x in target_ids_raw.split(",") if x.strip().isdigit()] if target_ids_raw else []
    scan_all = len(selected_ids) == 0

    job_id = storage.create_job("signal_scan", {
        "target_ids": selected_ids,
        "scan_all": scan_all,
    })
    background_tasks.add_task(_run_signal_scan_background, job_id, selected_ids if not scan_all else None)

    response = RedirectResponse(url=f"/signals?scan_job={job_id}", status_code=303)
    label = "全部目标" if scan_all else f"{len(selected_ids)} 个目标"
    encoded = urllib.parse.quote(f"success:🔍 正在扫描{label}，完成后自动更新")
    response.set_cookie(key="flash", value=encoded, max_age=5)
    return response


@app.post("/signals/mark-read")
def mark_signal_read(request: Request, id: int = Form(...)) -> RedirectResponse:
    storage = _storage()
    storage.mark_signal_alert_read(id)
    return _redirect_with_flash("/signals", "已标为已读")


@app.post("/signals/mark-all-read")
def mark_all_signals_read(request: Request) -> RedirectResponse:
    storage = _storage()
    storage.mark_all_signal_alerts_read()
    return _redirect_with_flash("/signals", "全部已标为已读")


# ── Email Generation ──────────────────────────────────────────────────────────

@app.get("/email/brief", response_class=HTMLResponse)
def email_brief_page(request: Request) -> Response:
    storage = _storage()
    briefs = storage.list_email_briefs(limit=10)
    jobs = storage.list_jobs(limit=50)

    brief_job_map = {}
    for j in jobs:
        if j["type"] == "email_generate" and j["params_json"]:
            try:
                params = json.loads(j["params_json"])
                bid = params.get("brief_id")
                if bid and bid not in brief_job_map:
                    brief_job_map[bid] = j
            except Exception:
                pass

    history = []
    for b in briefs:
        bid = int(b["id"])
        email_row = storage.get_latest_generated_email(bid)
        job = brief_job_map.get(bid)

        if email_row:
            status = "done"
            subject = email_row["subject"]
            email_id = int(email_row["id"])
        elif job and job["status"] == "failed":
            status = "failed"
            subject = "(生成失败)"
            email_id = None
        elif job and job["status"] in ("pending", "running"):
            status = "pending"
            subject = "(未生成)"
            email_id = None
        else:
            status = "pending"
            subject = "(未生成)"
            email_id = None

        history.append({
            "id": bid,
            "email_id": email_id,
            "company_name": b["company_name"],
            "goal": b["goal"],
            "subject": subject,
            "status": status,
            "job_id": int(job["id"]) if job else None,
            "job_error": job["error_message"] if job and job["status"] == "failed" else None,
            "created_at": b["created_at"],
        })

    return templates.TemplateResponse(request, "email_brief.html", {
        "title": "AI写邮件", "nav_active": "email",
        "flash": _pop_flash(request),
        "history": history,
    })


@app.post("/email/generate")
async def generate_email(request: Request, company_name: str = Form(...), target_product: str = Form(""),
                         goal: str = Form(...), pain_points: str = Form(""), additional_context: str = Form(""),
                         tone: str = Form("professional"), background_tasks: BackgroundTasks = None) -> RedirectResponse:
    _require_permission(request, "email.generate")
    from agent_app.schemas import EmailBrief
    from agent_app.safety import validate_email_brief_input
    validate_email_brief_input(pain_points, additional_context)

    storage = _storage()

    # Save brief immediately
    brief = EmailBrief(
        company_name=company_name.strip(),
        target_product=target_product.strip(),
        goal=goal.strip(),
        pain_points=pain_points.strip(),
        additional_context=additional_context.strip(),
        tone=tone,
    )
    brief_id = storage.insert_email_brief(brief)

    # Create job record and start background task
    job_id = storage.create_job("email_generate", {"brief_id": brief_id})

    def _run_email_generate_background(job_id: int, brief_id: int) -> None:
        from agent_app.schemas import EmailBrief, GeneratedEmail
        from agent_app.config import settings as _s
        from agent_app.llm_client import LLMClient
        from agent_app.react_agent import AgentExecutor, build_tools_for_email

        storage2 = _storage()
        try:
            storage2.update_job_status(job_id, "running")

            brief_row = storage2.get_email_brief(brief_id)
            if not brief_row:
                storage2.update_job_status(job_id, "failed", error="Brief不存在")
                return

            brief = EmailBrief(
                id=int(brief_row["id"]),
                company_name=brief_row["company_name"],
                target_product=brief_row["target_product"],
                goal=brief_row["goal"],
                pain_points=brief_row["pain_points"],
                additional_context=brief_row["additional_context"],
                tone=brief_row["tone"],
            )

            signal_rows = storage2.search_signal_alerts_by_target(brief.company_name, limit=5)
            signal_context = ""
            if signal_rows:
                signal_parts = []
                for s in signal_rows:
                    signal_parts.append(f"[{s['priority'].upper()}] {s['title']}: {s['summary']}")
                signal_context = "\n已知情报信号：\n" + "\n".join(signal_parts)

            def on_step(step: int, label: str, total: int):
                storage2.update_job_step(job_id, step, label, total)

            llm = LLMClient(_s)
            tools = build_tools_for_email()
            agent = AgentExecutor(llm=llm, tools=tools, max_steps=6, on_step=on_step)

            task = (
                f"为「{brief.company_name}」撰写一封{brief.tone}风格的销售邮件。\n"
                f"我们的产品/服务：{brief.target_product or '(未指定)'}\n"
                f"邮件目标：{brief.goal}\n"
                f"已知痛点：{brief.pain_points or '(未知)'}\n"
                f"其他上下文：{brief.additional_context or '(无)'}\n"
                f"{signal_context}\n\n"
                f"请先搜索该公司的最新动态和背景信息，再基于真实情报撰写邮件。"
            )

            output_schema = {
                "subject": "邮件主题",
                "body": "邮件正文（完整、专业）",
                "reasoning": "为什么这样写的简要说明",
            }

            result = agent.run(task=task, output_schema=output_schema)

            subject = result.answer.get("subject", f"Re: {brief.company_name}")
            body = result.answer.get("body", "")
            reasoning = result.answer.get("reasoning", "")

            step_log = json.dumps([s.to_dict() for s in result.steps], ensure_ascii=False)

            email = GeneratedEmail(
                brief_id=brief_id,
                subject=subject,
                body=body,
                reasoning=reasoning,
                lead_snapshot=step_log,
                signal_snapshot=signal_context or "无已知信号",
                model=_s.default_model,
            )
            email_id = storage2.insert_generated_email(email)
            storage2.update_job_status(job_id, "completed", result={"email_id": email_id, "brief_id": brief_id})
        except Exception as exc:
            storage2.update_job_status(job_id, "failed", error=str(exc))

    background_tasks.add_task(_run_email_generate_background, job_id, brief_id)
    return _redirect_with_flash("/email/brief", f"✉️ 邮件正在后台生成中，完成后可在下方查看")


@app.get("/email/preview/{email_id}", response_class=HTMLResponse)
def email_preview_page(request: Request, email_id: int) -> Response:
    from agent_app.schemas import EmailBrief, GeneratedEmail

    storage = _storage()
    email_row = storage.get_generated_email(email_id)
    if not email_row:
        raise HTTPException(status_code=404, detail="邮件不存在")

    brief_row = storage.get_email_brief(int(email_row["brief_id"]))
    if not brief_row:
        raise HTTPException(status_code=404, detail="Brief不存在")

    # Build brief object
    brief = EmailBrief(
        id=int(brief_row["id"]),
        company_name=brief_row["company_name"],
        target_product=brief_row["target_product"],
        goal=brief_row["goal"],
        pain_points=brief_row["pain_points"],
        additional_context=brief_row["additional_context"],
        tone=brief_row["tone"],
        created_at=brief_row["created_at"],
    )

    # Build email object
    email = GeneratedEmail(
        id=int(email_row["id"]),
        brief_id=int(email_row["brief_id"]),
        subject=email_row["subject"],
        body=email_row["body"],
        reasoning=email_row["reasoning"],
        lead_snapshot=email_row["lead_snapshot"],
        signal_snapshot=email_row["signal_snapshot"],
        model=email_row["model"],
        created_at=email_row["created_at"],
    )

    return templates.TemplateResponse(request, "email_preview.html", {
        "title": f"邮件预览 - {brief.company_name}", "nav_active": "email",
        "flash": _pop_flash(request),
        "brief": brief, "email": email, "enrichment": None,
    })


def _run_email_regen_background(job_id: int, email_id: int, feedback: str) -> None:
    """Background task: regenerate email with feedback."""
    import asyncio
    from agent_app.schemas import EmailBrief, GeneratedEmail
    from agent_app.email_gen import regenerate_email as _regen

    storage2 = _storage()
    try:
        storage2.update_job_status(job_id, "running")
        email_row = storage2.get_generated_email(email_id)
        brief_row = storage2.get_email_brief(int(email_row["brief_id"]))

        brief = EmailBrief(
            id=int(brief_row["id"]),
            company_name=brief_row["company_name"],
            target_product=brief_row["target_product"],
            goal=brief_row["goal"],
            pain_points=brief_row["pain_points"],
            additional_context=brief_row["additional_context"],
            tone=brief_row["tone"],
        )
        prev_email = GeneratedEmail(
            id=int(email_row["id"]),
            brief_id=int(email_row["brief_id"]),
            subject=email_row["subject"],
            body=email_row["body"],
            reasoning=email_row["reasoning"],
            lead_snapshot=email_row["lead_snapshot"],
            signal_snapshot=email_row["signal_snapshot"],
            model=email_row["model"],
        )

        new_email = asyncio.run(_regen(brief, prev_email, feedback))
        new_id = storage2.insert_generated_email(new_email)
        storage2.update_job_status(job_id, "completed", result={"email_id": new_id})
    except Exception as exc:
        storage2.update_job_status(job_id, "failed", error=str(exc))


@app.post("/email/regenerate/{email_id}")
async def regenerate_email_route(
    request: Request,
    email_id: int,
    feedback: str = Form(""),
    feedback_: str = Form(""),
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    fb = feedback or feedback_
    storage = _storage()

    email_row = storage.get_generated_email(email_id)
    if not email_row:
        raise HTTPException(status_code=404, detail="邮件不存在")

    job_id = storage.create_job("email_regenerate", {"email_id": email_id})
    if background_tasks:
        background_tasks.add_task(_run_email_regen_background, job_id, email_id, fb)

    return _redirect_with_flash(
        f"/email/preview/{email_id}?regen_job={job_id}",
        "✉️ 正在重新生成邮件，完成后自动更新"
    )


# ── Lead Detail / Edit / Suppress Management ──────────────────────────────────

@app.get("/leads/suppressed", response_class=HTMLResponse)
def suppressed_leads_page(request: Request) -> Response:
    storage = _storage()
    rows = storage.list_suppressed_leads()
    items = []
    for r in rows:
        lead = storage.get_lead(int(r["lead_id"]))
        items.append({
            "suppression_id": r["id"], "lead_id": r["lead_id"],
            "reason": r["reason"], "created_at": r["created_at"],
            "company": lead["company"] if lead else f"Lead #{r['lead_id']}",
        })
    return templates.TemplateResponse(request, "leads_suppressed.html", {
        "title": "抑制名单", "nav_active": "leads", "flash": _pop_flash(request),
        "items": items,
    })


@app.get("/leads/export")
def export_leads_route(request: Request) -> Response:
    storage = _storage()
    q = request.query_params.get("q", "")
    rows = storage.list_leads_paged(offset=0, limit=100000, search=q)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["company", "website", "industry", "pain_point", "contact_name", "email", "phone", "city", "country"])
    for r in rows:
        writer.writerow([r["company"], r["website"] or "", r["industry"] or "", r["pain_point"] or "",
                         r["contact_name"] or "", r["email"] or "", r["phone"] or "", r["city"] or "", r["country"] or ""])
    headers = {"Content-Disposition": "attachment; filename=leads_export.csv"}
    return Response(content=buf.getvalue(), media_type="text/csv", headers=headers)


@app.get("/leads/{lead_id}", response_class=HTMLResponse)
def lead_detail_page(request: Request, lead_id: int) -> Response:
    storage = _storage()
    row = storage.get_lead(lead_id)
    if not row:
        raise HTTPException(status_code=404, detail="线索不存在")
    lead = dict(row)
    enrichment = storage.get_lead_enrichment(lead_id)
    suppressed = storage.is_lead_suppressed(lead_id)
    return templates.TemplateResponse(request, "lead_detail.html", {
        "title": f"线索 - {lead['company']}", "nav_active": "leads", "flash": _pop_flash(request),
        "lead": lead, "enrichment": dict(enrichment) if enrichment else None, "suppressed": suppressed,
    })


@app.post("/leads/{lead_id}/edit")
async def edit_lead_post_route(request: Request, lead_id: int) -> RedirectResponse:
    _require_permission(request, "leads.import")
    storage = _storage()
    row = storage.get_lead(lead_id)
    if not row:
        raise HTTPException(status_code=404, detail="线索不存在")
    form = await request.form()
    data = {}
    for key in ["company", "website", "industry", "pain_point", "notes",
                 "contact_name", "contact_title", "email", "phone", "linkedin", "twitter",
                 "country", "city", "address", "employee_size", "revenue", "business_model", "founding_year"]:
        val = form.get(key)
        if val is not None:
            data[key] = str(val).strip()
    if data:
        storage.update_lead(lead_id, data)
    return _redirect_with_flash(f"/leads/{lead_id}", "线索已更新")


@app.post("/leads/{lead_id}/unsuppress")
def unsuppress_lead_route(request: Request, lead_id: int) -> RedirectResponse:
    _require_permission(request, "leads.import")
    storage = _storage()
    storage.unsuppress_lead(lead_id)
    return _redirect_with_flash("/leads/suppressed", "已取消抑制")


# ── Campaign Detail / Status ──────────────────────────────────────────────────

@app.get("/campaigns/{campaign_id}", response_class=HTMLResponse)
def campaign_detail_page(request: Request, campaign_id: int) -> Response:
    storage = _storage()
    campaign = storage.get_campaign(campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="活动不存在")
    lead_count = storage.count_campaign_leads(campaign_id)
    drafts = storage.list_drafts(campaign_id)
    draft_stats = {"total": len(drafts), "approved": 0, "blocked": 0, "draft": 0}
    for d in drafts:
        s = str(d["status"])
        if s in draft_stats:
            draft_stats[s] += 1
    return templates.TemplateResponse(request, "campaign_detail.html", {
        "title": f"活动 - {campaign['name']}", "nav_active": "campaigns", "flash": _pop_flash(request),
        "campaign": dict(campaign), "lead_count": lead_count, "draft_stats": draft_stats,
    })


@app.post("/campaigns/{campaign_id}/status")
def update_campaign_status_route(request: Request, campaign_id: int, status: str = Form(...)) -> RedirectResponse:
    _require_permission(request, "campaigns.edit")
    storage = _storage()
    storage.update_campaign_status(campaign_id, status)
    return _redirect_with_flash(f"/campaigns/{campaign_id}", f"状态已更新为 {status}")


@app.post("/campaigns/{campaign_id}/leads/add")
async def add_leads_to_campaign(request: Request, campaign_id: int) -> RedirectResponse:
    _require_permission(request, "campaigns.edit")
    form = await request.form()
    lead_ids_raw = str(form.get("lead_ids", ""))
    lead_ids = [int(x) for x in lead_ids_raw.split(",") if x.strip().isdigit()]
    storage = _storage()
    if lead_ids:
        storage.link_leads_to_campaign(campaign_id, lead_ids)
    return _redirect_with_flash(f"/campaigns/{campaign_id}", f"已关联 {len(lead_ids)} 条线索")


# ── Email Accounts Management ──────────────────────────────────────────────────

@app.get("/email-accounts", response_class=HTMLResponse)
def email_accounts_page(request: Request) -> Response:
    user = _current_user_from_cookie(request)
    if not user:
        return RedirectResponse(url="/auth/login", status_code=303)
    storage = _storage()
    accounts = storage.list_email_accounts(user["id"])
    account_list = [dict(a) for a in accounts]
    return templates.TemplateResponse(request, "email_accounts.html", {
        "title": "发送邮箱管理", "nav_active": "email_accounts", "flash": _pop_flash(request),
        "accounts": account_list,
        "presets": Storage.PROVIDER_PRESETS,
    })


@app.post("/email-accounts/add")
async def add_email_account(request: Request) -> RedirectResponse:
    user = _current_user_from_cookie(request)
    if not user:
        raise HTTPException(status_code=401)
    form = await request.form()
    provider = str(form.get("provider", "custom"))
    email_address = str(form.get("email_address", "")).strip()
    password = str(form.get("smtp_password", "")).strip()
    from_name = str(form.get("from_name", "")).strip()

    if not email_address or not password:
        return _redirect_with_flash("/email-accounts", "邮箱地址和密码/授权码不能为空", "error")

    preset = Storage.PROVIDER_PRESETS.get(provider, Storage.PROVIDER_PRESETS["custom"])

    if provider != "custom":
        smtp_host = preset["smtp_host"]
        smtp_port = preset["smtp_port"]
        use_ssl = preset.get("use_ssl", False)
        use_tls = preset.get("use_tls", True)
    else:
        smtp_host = str(form.get("smtp_host", "")).strip()
        smtp_port = int(form.get("smtp_port", 587) or 587)
        use_ssl = form.get("use_ssl") == "1"
        use_tls = form.get("use_tls") == "1"

    smtp_user = str(form.get("smtp_user", "")).strip() or email_address

    if not smtp_host:
        return _redirect_with_flash("/email-accounts", "请填写 SMTP 服务器地址", "error")

    storage = _storage()
    account_id = storage.create_email_account(
        user_id=user["id"], provider=provider, email_address=email_address,
        smtp_host=smtp_host, smtp_port=smtp_port, smtp_user=smtp_user, smtp_password=password,
        use_ssl=use_ssl, use_tls=use_tls, from_name=from_name,
        label=f"{preset['label']} ({email_address})" if provider != "custom" else email_address,
    )

    from agent_app.email_sender import test_smtp_account
    account_row = storage.get_email_account(account_id)
    ok, msg = test_smtp_account(account_row)
    if ok:
        storage.mark_email_account_verified(account_id)
        first = len(storage.list_email_accounts(user["id"])) == 1
        if first:
            storage.set_default_email_account(user["id"], account_id)
        return _redirect_with_flash("/email-accounts", f"✅ {email_address} 添加成功，连接已验证")
    else:
        return _redirect_with_flash("/email-accounts", f"⚠️ 已保存但验证失败：{msg}", "warning")


@app.post("/email-accounts/{account_id}/test")
def test_email_account_route(request: Request, account_id: int) -> RedirectResponse:
    storage = _storage()
    row = storage.get_email_account(account_id)
    if not row:
        raise HTTPException(status_code=404)
    from agent_app.email_sender import test_smtp_account
    ok, msg = test_smtp_account(row)
    if ok:
        storage.mark_email_account_verified(account_id)
        return _redirect_with_flash("/email-accounts", f"✅ 连接测试成功")
    return _redirect_with_flash("/email-accounts", f"❌ {msg}", "error")


@app.post("/email-accounts/{account_id}/default")
def set_default_email_account_route(request: Request, account_id: int) -> RedirectResponse:
    user = _current_user_from_cookie(request)
    if not user:
        raise HTTPException(status_code=401)
    storage = _storage()
    storage.set_default_email_account(user["id"], account_id)
    return _redirect_with_flash("/email-accounts", "已设为默认发送账户")


@app.post("/email-accounts/{account_id}/delete")
def delete_email_account_route(request: Request, account_id: int) -> RedirectResponse:
    storage = _storage()
    storage.delete_email_account(account_id)
    return _redirect_with_flash("/email-accounts", "账户已删除")


# ── Bulk Email Sending ─────────────────────────────────────────────────────────

@app.get("/campaigns/{campaign_id}/send", response_class=HTMLResponse)
def campaign_send_page(request: Request, campaign_id: int) -> Response:
    _require_permission(request, "campaigns.edit")
    storage = _storage()
    campaign = storage.get_campaign(campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="活动不存在")

    drafts = storage.list_drafts(campaign_id)
    approved = [d for d in drafts if str(d["status"]) == "approved"]

    sendable_count = 0
    no_email_count = 0
    suppressed_count = 0
    for d in approved:
        lead = storage.get_lead(int(d["lead_id"]))
        if not lead:
            continue
        if storage.is_lead_suppressed(int(d["lead_id"])):
            suppressed_count += 1
            continue
        email = str(lead["email"] or "").strip()
        if not email or "@" not in email:
            no_email_count += 1
            continue
        sendable_count += 1

    batches = storage.list_send_batches(campaign_id)
    batch_list = [dict(b) for b in batches]

    from agent_app.email_sender import SEND_TYPE_LABELS
    user = _current_user_from_cookie(request)
    email_accounts = storage.get_all_verified_accounts() if user else []
    has_sender = bool(email_accounts) or settings.smtp_configured
    return templates.TemplateResponse(request, "campaign_send.html", {
        "title": f"发送邮件 - {campaign['name']}", "nav_active": "campaigns",
        "flash": _pop_flash(request),
        "campaign": dict(campaign), "campaign_id": campaign_id,
        "total_approved": len(approved),
        "sendable_count": sendable_count,
        "no_email_count": no_email_count,
        "suppressed_count": suppressed_count,
        "batches": batch_list,
        "send_type_labels": SEND_TYPE_LABELS,
        "smtp_configured": has_sender,
        "email_accounts": [dict(a) for a in email_accounts],
    })


def _run_batch_send_background(job_id: int, campaign_id: int, send_type: str, user_id: int, email_account_id: int = 0) -> None:
    from agent_app.email_sender import run_batch_send
    from agent_app.config import settings as _s

    storage = _storage()
    try:
        storage.update_job_status(job_id, "running")
        storage.update_job_step(job_id, 1, "📧 准备发送队列", 3)

        def on_progress(current, total, progress):
            storage.update_job_step(
                job_id, 2,
                f"📤 发送中 {progress['sent']}/{progress['total']} (失败{progress['failed']})",
                3,
            )

        batch_id = run_batch_send(
            storage, _s, campaign_id=campaign_id,
            send_type=send_type, created_by=user_id,
            on_progress=on_progress,
            email_account_id=email_account_id or None,
        )
        final = storage.update_send_batch_progress(batch_id)
        storage.update_job_step(job_id, 3, f"✅ 发送完成 成功{final['sent']} 失败{final['failed']}", 3)
        storage.update_job_status(job_id, "completed", result={
            "batch_id": batch_id,
            "campaign_id": campaign_id,
            **final,
        })
    except Exception as exc:
        storage.update_job_status(job_id, "failed", error=str(exc))


@app.post("/campaigns/{campaign_id}/send")
async def campaign_send_action(
    request: Request,
    campaign_id: int,
    send_type: str = Form("first_touch"),
    email_account_id: int = Form(0),
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    _require_permission(request, "campaigns.edit")

    storage = _storage()
    has_account = email_account_id > 0
    if not has_account and not settings.smtp_configured:
        return _redirect_with_flash(f"/campaigns/{campaign_id}/send", "请先添加发送邮箱账户", "error")

    user = _current_user_from_cookie(request)
    user_id = user["id"] if user else 0

    storage = _storage()
    job_id = storage.create_job("email_batch_send", {
        "campaign_id": campaign_id,
        "send_type": send_type,
    })

    if background_tasks:
        background_tasks.add_task(_run_batch_send_background, job_id, campaign_id, send_type, user_id, email_account_id)

    response = RedirectResponse(url=f"/campaigns/{campaign_id}/send?job={job_id}", status_code=303)
    from agent_app.email_sender import SEND_TYPE_LABELS
    label = SEND_TYPE_LABELS.get(send_type, send_type)
    encoded = urllib.parse.quote(f"success:📧 正在发送「{label}」，完成后自动更新")
    response.set_cookie(key="flash", value=encoded, max_age=10)
    return response


@app.get("/campaigns/{campaign_id}/send/batch/{batch_id}", response_class=HTMLResponse)
def send_batch_detail(request: Request, campaign_id: int, batch_id: int) -> Response:
    storage = _storage()
    batch = storage.get_send_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="批次不存在")

    logs = storage.list_send_logs(batch_id)
    log_list = []
    for l in logs:
        lead = storage.get_lead(int(l["lead_id"]))
        log_list.append({
            **dict(l),
            "company": lead["company"] if lead else f"Lead #{l['lead_id']}",
        })

    from agent_app.email_sender import SEND_TYPE_LABELS
    return templates.TemplateResponse(request, "send_batch_detail.html", {
        "title": f"发送批次 #{batch_id}", "nav_active": "campaigns",
        "flash": _pop_flash(request),
        "campaign_id": campaign_id,
        "batch": dict(batch),
        "logs": log_list,
        "send_type_label": SEND_TYPE_LABELS.get(batch["send_type"], batch["send_type"]),
    })


@app.post("/campaigns/{campaign_id}/send/retry/{batch_id}")
async def retry_failed_sends(
    request: Request,
    campaign_id: int,
    batch_id: int,
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    _require_permission(request, "campaigns.edit")
    storage = _storage()
    failed_logs = list(storage.conn.execute(
        "SELECT id FROM email_send_logs WHERE batch_id = ? AND status = 'failed'", (batch_id,)))
    if not failed_logs:
        return _redirect_with_flash(f"/campaigns/{campaign_id}/send/batch/{batch_id}", "没有失败的记录", "warning")

    for log in failed_logs:
        storage.conn.execute("UPDATE email_send_logs SET status = 'pending', error_message = NULL WHERE id = ?", (int(log["id"]),))
    storage.conn.commit()

    storage.conn.execute("UPDATE email_send_batches SET status = 'sending' WHERE id = ?", (batch_id,))
    storage.conn.commit()

    def _retry_background():
        from agent_app.email_sender import send_single_email, _create_smtp_connection
        from agent_app.config import settings as _s
        import time as _time
        st = _storage()
        pending = st.list_pending_send_logs(batch_id)
        if not pending:
            return
        smtp = None
        try:
            smtp = _create_smtp_connection(_s)
        except Exception as exc:
            for p in pending:
                st.mark_send_log_failed(int(p["id"]), f"SMTP重连失败: {exc}")
            st.update_send_batch_progress(batch_id)
            return
        interval = 1.0 / max(_s.email_rate_limit, 0.1)
        for i, log in enumerate(pending):
            try:
                send_single_email(_s, log["to_email"], log["to_name"], log["subject"], log["body"], smtp_conn=smtp)
                st.mark_send_log_sent(int(log["id"]))
            except Exception as exc:
                st.mark_send_log_failed(int(log["id"]), str(exc)[:500])
            if i < len(pending) - 1:
                _time.sleep(interval)
        if smtp:
            try:
                smtp.quit()
            except Exception:
                pass
        st.update_send_batch_progress(batch_id)

    if background_tasks:
        background_tasks.add_task(_retry_background)

    return _redirect_with_flash(
        f"/campaigns/{campaign_id}/send/batch/{batch_id}",
        f"正在重试 {len(failed_logs)} 封失败邮件")


# ── Signal Target Edit / Toggle / Alert Delete ────────────────────────────────

@app.post("/signals/targets/{target_id}/edit")
async def edit_signal_target_route(request: Request, target_id: int) -> RedirectResponse:
    _require_permission(request, "signals.manage")
    form = await request.form()
    name = str(form.get("name", "")).strip()
    keywords_raw = str(form.get("keywords", ""))
    target_type = str(form.get("type", "competitor"))
    kw_list = [k.strip() for k in keywords_raw.splitlines() if k.strip()]
    storage = _storage()
    storage.update_signal_target(target_id, name, kw_list, target_type)
    return _redirect_with_flash("/signals", "监控目标已更新")


@app.post("/signals/targets/{target_id}/toggle")
def toggle_signal_target_route(request: Request, target_id: int) -> RedirectResponse:
    _require_permission(request, "signals.manage")
    storage = _storage()
    target = storage.get_signal_target(target_id)
    if target:
        storage.set_signal_target_active(target_id, not bool(target["is_active"]))
    return _redirect_with_flash("/signals", "目标状态已切换")


@app.post("/signals/alerts/{alert_id}/delete")
def delete_signal_alert_route(request: Request, alert_id: int) -> RedirectResponse:
    _require_permission(request, "signals.manage")
    storage = _storage()
    storage.delete_signal_alert(alert_id)
    return _redirect_with_flash("/signals", "信号已删除")


# ── Scheduled Tasks ────────────────────────────────────────────────────────────

@app.get("/scheduled-tasks", response_class=HTMLResponse)
def scheduled_tasks_page(request: Request) -> Response:
    _require_permission(request, "campaigns.edit")
    storage = _storage()
    tasks = storage.list_scheduled_tasks()
    from agent_app.scheduler import TASK_TYPES, INTERVAL_PRESETS
    task_list = []
    for t in tasks:
        params = json.loads(t["params_json"]) if t["params_json"] else {}
        task_list.append({**dict(t), "params": params,
                          "type_label": TASK_TYPES.get(t["task_type"], t["task_type"])})
    return templates.TemplateResponse(request, "scheduled_tasks.html", {
        "title": "定时任务", "nav_active": "scheduled", "flash": _pop_flash(request),
        "tasks": task_list, "task_types": TASK_TYPES,
        "interval_presets": INTERVAL_PRESETS,
        "signal_targets": [dict(t) for t in storage.list_signal_targets()],
    })


@app.post("/scheduled-tasks/create")
async def create_scheduled_task_route(request: Request) -> RedirectResponse:
    _require_permission(request, "campaigns.edit")
    form = await request.form()

    name = str(form.get("name", "")).strip()
    task_type = str(form.get("task_type", ""))
    interval_minutes = int(form.get("interval_minutes", 1440))

    if not name:
        return _redirect_with_flash("/scheduled-tasks", "任务名称不能为空", "error")

    params = {}
    if task_type == "search_leads":
        params["keyword"] = str(form.get("keyword", "")).strip()
        params["max_results"] = int(form.get("max_results", 10))
        params["auto_import"] = form.get("auto_import") == "1"
        if not params["keyword"]:
            return _redirect_with_flash("/scheduled-tasks", "搜索关键词不能为空", "error")
    elif task_type == "signal_scan":
        target_ids_raw = str(form.get("target_ids", ""))
        params["target_ids"] = [int(x) for x in target_ids_raw.split(",") if x.strip().isdigit()]

    from agent_app.scheduler import compute_next_run
    next_run = compute_next_run(interval_minutes)

    storage = _storage()
    user = _current_user_from_cookie(request)
    storage.create_scheduled_task(
        name=name, task_type=task_type, params=params,
        interval_minutes=interval_minutes, next_run_at=next_run,
        created_by=user["id"] if user else None,
    )

    from agent_app.scheduler import INTERVAL_PRESETS
    interval_label = next((lbl for mins, lbl in INTERVAL_PRESETS if mins == interval_minutes), f"每{interval_minutes}分钟")
    return _redirect_with_flash("/scheduled-tasks", f"已创建定时任务「{name}」({interval_label})")


@app.post("/scheduled-tasks/{task_id}/toggle")
def toggle_scheduled_task_route(request: Request, task_id: int) -> RedirectResponse:
    _require_permission(request, "campaigns.edit")
    storage = _storage()
    new_state = storage.toggle_scheduled_task(task_id)
    label = "已启用" if new_state else "已暂停"
    return _redirect_with_flash("/scheduled-tasks", f"任务 {label}")


@app.post("/scheduled-tasks/{task_id}/delete")
def delete_scheduled_task_route(request: Request, task_id: int) -> RedirectResponse:
    _require_permission(request, "campaigns.edit")
    storage = _storage()
    storage.delete_scheduled_task(task_id)
    return _redirect_with_flash("/scheduled-tasks", "任务已删除")


@app.post("/scheduled-tasks/{task_id}/run-now")
async def run_task_now_route(
    request: Request, task_id: int,
    background_tasks: BackgroundTasks = None,
) -> RedirectResponse:
    _require_permission(request, "campaigns.edit")
    storage = _storage()
    task = storage.get_scheduled_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    def _run():
        from agent_app.scheduler import execute_task, compute_next_run, _get_storage
        st = _get_storage()
        task_row = st.get_scheduled_task(task_id)
        if not task_row:
            return
        st.mark_task_started(task_id)
        interval = int(task_row["interval_minutes"])
        next_run = compute_next_run(interval)
        try:
            execute_task(task_row)
            st.mark_task_completed(task_id, next_run)
        except Exception as exc:
            st.mark_task_failed(task_id, str(exc), next_run)

    if background_tasks:
        background_tasks.add_task(_run)

    return _redirect_with_flash("/scheduled-tasks", f"正在执行「{task['name']}」")


# ── Job Status API ────────────────────────────────────────────────────────────

@app.get("/jobs/{job_id}", response_class=JSONResponse)
def job_status(request: Request, job_id: int) -> JSONResponse:
    """Poll job status from frontend."""
    from datetime import datetime as _dt, timezone as _tz
    storage = _storage()
    job = storage.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在")

    status = job["status"]
    error_msg = job["error_message"]

    if status == "running" and job["updated_at"]:
        try:
            updated = _dt.fromisoformat(job["updated_at"].replace("Z", "+00:00"))
            age = (_dt.now(_tz.utc) - updated).total_seconds()
            if age > 300:
                storage.update_job_status(job_id, "failed", error="任务超时（超过5分钟无响应）")
                status = "failed"
                error_msg = "任务超时（超过5分钟无响应）"
        except Exception:
            pass

    return JSONResponse({
        "id": job["id"],
        "type": job["type"],
        "status": status,
        "result": json.loads(job["result_json"]) if job["result_json"] else None,
        "error": error_msg,
        "created_at": job["created_at"],
        "updated_at": job["updated_at"],
        "completed_at": job["completed_at"],
    })


@app.get("/jobs", response_class=JSONResponse)
def list_jobs(request: Request, limit: int = 20) -> JSONResponse:
    """List recent jobs."""
    storage = _storage()
    jobs = storage.list_jobs(limit=limit)
    return JSONResponse([{
        "id": j["id"], "type": j["type"], "status": j["status"],
        "error": j["error_message"],
        "created_at": j["created_at"],
        "completed_at": j["completed_at"],
    } for j in jobs])
