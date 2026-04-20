from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Optional

from agent_app.billing import BillingGuard
from agent_app.billing_provider import ProviderStatus, get_billing_provider
from agent_app.config import Settings
from agent_app.executor import Executor
from agent_app.llm_client import LLMClient
from agent_app.planner import Planner
from agent_app.reply_classifier import classify_reply
from agent_app.schemas import Campaign, Lead, MessageDraft, Reply, StrategyPlan
from agent_app.storage import Storage
from agent_app.webhooks import process_stripe_webhook


def init_status(settings: Settings) -> ProviderStatus:
    return get_billing_provider(settings).status()


def resolve_account_id(storage: Storage, settings: Settings, account_id: Optional[int]) -> int:
    if account_id is not None:
        return account_id
    return storage.ensure_default_account(settings.default_account_name)


def create_account(storage: Storage, *, name: str, plan_tier: str = "free") -> int:
    return storage.get_or_create_account(name=name, plan_tier=plan_tier)


def list_accounts(storage: Storage):
    return storage.list_accounts()


def list_campaigns(storage: Storage, *, account_id: Optional[int] = None):
    return storage.list_campaigns(account_id)


def set_account_plan(storage: Storage, *, account_id: int, plan_tier: str) -> None:
    storage.set_account_plan(account_id, plan_tier)


def _decode_csv_bytes(csv_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb2312", "gb18030", "latin-1"):
        try:
            return csv_bytes.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return csv_bytes.decode("utf-8", errors="replace")


def _parse_leads_csv_text(csv_text: str) -> list[Lead]:
    leads: list[Lead] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        company = (row.get("company") or row.get("公司") or row.get("公司名称") or "").strip()
        if not company:
            continue
        leads.append(
            Lead(
                company=company,
                website=(row.get("website") or row.get("网址") or "").strip(),
                industry=(row.get("industry") or row.get("行业") or "").strip(),
                pain_point=(row.get("pain_point") or row.get("痛点") or "").strip(),
                notes=(row.get("notes") or row.get("备注") or "").strip(),
                contact_name=(row.get("contact_name") or row.get("联系人") or "").strip(),
                contact_title=(row.get("contact_title") or row.get("职位") or "").strip(),
                email=(row.get("email") or row.get("邮箱") or "").strip(),
                phone=(row.get("phone") or row.get("电话") or "").strip(),
                linkedin=(row.get("linkedin") or "").strip(),
                twitter=(row.get("twitter") or "").strip(),
                country=(row.get("country") or row.get("国家") or "").strip(),
                city=(row.get("city") or row.get("城市") or "").strip(),
                address=(row.get("address") or row.get("地址") or "").strip(),
                employee_size=(row.get("employee_size") or row.get("员工规模") or "").strip(),
                revenue=(row.get("revenue") or row.get("营收") or "").strip(),
                business_model=(row.get("business_model") or row.get("商业模式") or "").strip(),
                founding_year=(row.get("founding_year") or row.get("成立年份") or "").strip(),
            )
        )
    return leads


def _parse_replies_csv_text(csv_text: str, campaign_id: int) -> list[Reply]:
    replies: list[Reply] = []
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        lead_id = int((row.get("lead_id") or "0").strip() or "0")
        if lead_id <= 0:
            raise RuntimeError("Each reply row must include lead_id")

        draft_raw = (row.get("draft_id") or "").strip()
        draft_id = int(draft_raw) if draft_raw else None

        reply_text = (row.get("reply_text") or "").strip()
        if not reply_text:
            raise RuntimeError("Each reply row must include reply_text")

        replies.append(
            Reply(
                campaign_id=campaign_id,
                lead_id=lead_id,
                draft_id=draft_id,
                reply_text=reply_text,
            )
        )
    return replies


def import_leads_from_csv(storage: Storage, *, csv_path: str) -> int:
    path = Path(csv_path)
    if not path.exists():
        raise RuntimeError(f"CSV not found: {csv_path}")

    with path.open("r", encoding="utf-8") as f:
        csv_text = f.read()

    leads = _parse_leads_csv_text(csv_text)
    return storage.insert_leads(leads)


def import_leads_from_bytes(storage: Storage, *, csv_bytes: bytes) -> int:
    csv_text = _decode_csv_bytes(csv_bytes)
    leads = _parse_leads_csv_text(csv_text)
    return storage.insert_leads(leads)


def import_leads_from_bytes_dedup(storage: Storage, *, csv_bytes: bytes) -> tuple[int, int]:
    csv_text = _decode_csv_bytes(csv_bytes)
    leads = _parse_leads_csv_text(csv_text)
    for lead in leads:
        lead.source = "csv"
    return storage.insert_leads_dedup(leads)


def import_replies_from_csv(storage: Storage, *, campaign_id: int, csv_path: str) -> int:
    path = Path(csv_path)
    if not path.exists():
        raise RuntimeError(f"CSV not found: {csv_path}")

    with path.open("r", encoding="utf-8") as f:
        csv_text = f.read()

    replies = _parse_replies_csv_text(csv_text, campaign_id)
    for reply in replies:
        storage.insert_reply(reply)
    return len(replies)


def import_replies_from_bytes(storage: Storage, *, campaign_id: int, csv_bytes: bytes) -> int:
    csv_text = _decode_csv_bytes(csv_bytes)
    replies = _parse_replies_csv_text(csv_text, campaign_id)
    for reply in replies:
        storage.insert_reply(reply)
    return len(replies)


def plan_campaign(
    storage: Storage,
    settings: Settings,
    *,
    name: str,
    offer: str,
    tone: str = "professional",
    goal: str = "book discovery call",
    account_id: Optional[int] = None,
) -> tuple[int, StrategyPlan, int]:
    resolved_account_id = resolve_account_id(storage, settings, account_id)

    llm = LLMClient(settings)
    planner = Planner(llm)

    campaign = Campaign(name=name, offer=offer, tone=tone, goal=goal, account_id=resolved_account_id)
    campaign_id = storage.insert_campaign(campaign, account_id=resolved_account_id)

    leads_rows = storage.list_leads()
    if not leads_rows:
        raise RuntimeError("No leads found. Run import-leads first.")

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

    plan, token_in, token_out = planner.build_strategy(campaign, leads)
    storage.insert_plan(campaign_id, plan.model_dump_json())
    storage.update_usage(resolved_account_id, BillingGuard(settings, storage).month_key(), 0, token_in, token_out)
    return campaign_id, plan, resolved_account_id


def generate_drafts(
    storage: Storage,
    settings: Settings,
    *,
    campaign_id: int,
    mode: str = "review",
    account_id: Optional[int] = None,
) -> tuple[list[MessageDraft], int]:
    resolved_account_id = resolve_account_id(storage, settings, account_id)

    billing = BillingGuard(settings, storage)

    campaign_lead_ids = storage.list_campaign_lead_ids(campaign_id)
    if campaign_lead_ids:
        leads_rows = storage.list_campaign_leads(campaign_id)
    else:
        leads_rows = storage.list_leads()
    if not leads_rows:
        raise RuntimeError("No leads found")

    plan_json = storage.latest_plan_json(campaign_id)
    if not plan_json:
        raise RuntimeError("No plan found for campaign")

    campaign_account_id = storage.campaign_account_id(campaign_id)
    if campaign_account_id is not None and campaign_account_id != resolved_account_id:
        raise RuntimeError(f"Campaign {campaign_id} does not belong to account {resolved_account_id}")

    billing.assert_can_generate(resolved_account_id, len(leads_rows))

    campaign_rows = [r for r in storage.list_campaigns(resolved_account_id) if int(r["id"]) == campaign_id]
    if not campaign_rows:
        raise RuntimeError("Campaign not found")

    c = campaign_rows[0]
    campaign = Campaign(
        id=int(c["id"]),
        account_id=int(c["account_id"]) if c["account_id"] is not None else None,
        name=str(c["name"]),
        offer=str(c["offer"]),
        tone=str(c["tone"]),
        goal=str(c["goal"]),
    )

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
        if not storage.is_lead_suppressed(int(r["id"]))
    ]

    if not leads:
        raise RuntimeError("All leads are suppressed. No active leads to generate drafts for.")

    existing_drafts = storage.list_drafts(campaign_id)
    existing_lead_ids = {int(d["lead_id"]) for d in existing_drafts}
    leads = [l for l in leads if l.id not in existing_lead_ids]

    if not leads:
        raise RuntimeError("All leads already have drafts for this campaign.")

    plan = StrategyPlan.model_validate(json.loads(plan_json))

    llm = LLMClient(settings)

    drafts, token_in, token_out = Executor().run_campaign(
        campaign_id=campaign_id,
        campaign=campaign,
        leads=leads,
        plan=plan,
        mode=mode,
        llm=llm,
    )

    for draft in drafts:
        storage.insert_draft(draft)

    billing.record_generation(resolved_account_id, len(drafts), token_input=token_in, token_output=token_out)
    return drafts, resolved_account_id


def list_drafts(storage: Storage, *, campaign_id: int):
    return storage.list_drafts(campaign_id)


def export_drafts(storage: Storage, *, campaign_id: int, output_path: str) -> int:
    rows = storage.list_drafts(campaign_id)
    if not rows:
        raise RuntimeError("No drafts found")

    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "company",
                "subject",
                "first_touch",
                "follow_up_1",
                "follow_up_2",
                "status",
                "strategy_angle",
                "variant",
                "ab_test_id",
            ]
        )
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

    return len(rows)


def classify_replies(storage: Storage, settings: Settings, *, campaign_id: int, model: str = "rules") -> int:
    rows = storage.list_replies(campaign_id)
    if not rows:
        raise RuntimeError("No replies found")

    llm = LLMClient(settings) if model.strip().lower() == "llm" else None

    updated = 0
    for row in rows:
        intent, confidence, version = classify_reply(str(row["reply_text"]), mode=model, llm=llm)
        storage.update_reply_classification(int(row["id"]), intent, confidence, version)
        updated += 1

    return updated


def reply_stats(storage: Storage, *, campaign_id: int):
    return storage.reply_stats(campaign_id)


def auto_process_replies(storage: Storage, settings: Settings, *, campaign_id: int) -> list[dict]:
    from agent_app.reply_actions import generate_reply_action

    rows = storage.list_replies(campaign_id)
    if not rows:
        raise RuntimeError("No replies found")

    unclassified = [r for r in rows if str(r["intent"]) == "unknown"]
    if unclassified:
        classify_replies(storage, settings, campaign_id=campaign_id, model="rules")

    rows = storage.list_replies(campaign_id)

    actions: list[dict] = []
    for row in rows:
        intent = str(row["intent"])
        lead_id = int(row["lead_id"])
        reply_id = int(row["id"])

        if storage.has_reply_action(reply_id):
            continue

        lead = storage.get_lead(lead_id)
        company = str(lead["company"]) if lead else ""
        draft_row = storage.get_draft(int(row["draft_id"])) if row["draft_id"] else None
        original_subject = str(draft_row["subject"]) if draft_row else ""

        if intent == "unsubscribe":
            storage.suppress_lead(lead_id, reason="unsubscribe")
            action_data = {
                "reply_id": reply_id, "lead_id": lead_id, "intent": intent,
                "action": "suppress", "suggested_reply": "",
                "reason": "Auto-suppressed due to unsubscribe request",
            }
            actions.append(action_data)
            storage.insert_reply_action(campaign_id, reply_id, lead_id, intent, "suppress", "", action_data["reason"])
            continue

        if intent == "not_interested":
            storage.suppress_lead(lead_id, reason="not_interested")
            action_data = {
                "reply_id": reply_id, "lead_id": lead_id, "intent": intent,
                "action": "suppress", "suggested_reply": "",
                "reason": "Auto-suppressed due to not interested response",
            }
            actions.append(action_data)
            storage.insert_reply_action(campaign_id, reply_id, lead_id, intent, "suppress", "", action_data["reason"])
            continue

        if intent in ("meeting_request", "interested", "out_of_office"):
            try:
                result = generate_reply_action(
                    settings, intent=intent, reply_text=str(row["reply_text"]),
                    company=company, original_subject=original_subject,
                )
                action_data = {
                    "reply_id": reply_id, "lead_id": lead_id, "intent": intent,
                    "action": result.get("action", "wait"),
                    "suggested_reply": result.get("suggested_reply", ""),
                    "reason": result.get("reason", ""),
                }
            except Exception:
                action_data = {
                    "reply_id": reply_id, "lead_id": lead_id, "intent": intent,
                    "action": "wait", "suggested_reply": "",
                    "reason": "LLM action generation failed",
                }
            actions.append(action_data)
            storage.insert_reply_action(
                campaign_id, reply_id, lead_id, intent,
                action_data["action"], action_data["suggested_reply"], action_data["reason"],
            )

    return actions


def stats_snapshot(storage: Storage, settings: Settings, *, account_id: Optional[int] = None):
    resolved_account_id = resolve_account_id(storage, settings, account_id)
    month = BillingGuard(settings, storage).month_key()
    usage = storage.get_usage(resolved_account_id, month)
    plan = storage.get_account_plan(resolved_account_id)
    limit = settings.plan_limit(plan)
    return resolved_account_id, month, usage, plan, limit


def campaign_performance(storage: Storage, *, campaign_id: int) -> dict:
    return storage.campaign_performance(campaign_id)


def campaign_insights(storage: Storage, settings: Settings, *, campaign_id: int) -> dict:
    from agent_app.insights import generate_campaign_insight

    perf = storage.campaign_performance(campaign_id)
    campaign_rows = storage.list_campaigns()
    campaign_name = ""
    for c in campaign_rows:
        if int(c["id"]) == campaign_id:
            campaign_name = str(c["name"])
            break

    try:
        insight = generate_campaign_insight(settings, perf, campaign_name=campaign_name)
    except Exception:
        insight = {
            "summary": "无法生成 AI 洞察",
            "recommendations": [],
            "best_angle": "",
        }

    return {"performance": perf, "insight": insight}


def process_stripe_webhook_event(storage: Storage, settings: Settings, *, payload: bytes, signature: str) -> str:
    return process_stripe_webhook(storage, settings, payload, signature)
