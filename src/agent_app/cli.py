from __future__ import annotations

from typing import Optional

import typer
from dotenv import load_dotenv

from agent_app.config import settings
from agent_app.services import (
    classify_replies as classify_replies_service,
    create_account,
    export_drafts,
    generate_drafts as generate_drafts_service,
    import_leads_from_csv,
    import_replies_from_csv,
    init_status,
    list_accounts,
    list_drafts,
    plan_campaign as plan_campaign_service,
    reply_stats as reply_stats_service,
    set_account_plan,
    stats_snapshot,
)
from agent_app.storage import Storage

app = typer.Typer(help="Sales Outreach Copilot CLI")
load_dotenv()


def _fail(message: str) -> None:
    typer.echo(message, err=True)
    raise typer.Exit(code=1)


def _storage() -> Storage:
    settings.ensure_paths()
    storage = Storage(settings.agent_db_path)
    storage.init_db()
    storage.ensure_default_account(settings.default_account_name)
    return storage


@app.command("init")
def init_command() -> None:
    storage = _storage()
    _ = storage
    if settings.app_env == "production" and settings.using_default_key:
        _fail("Refusing to run in production with default API key")

    provider = init_status(settings)
    typer.echo(f"Initialized. DB: {settings.agent_db_path}")
    typer.echo(f"Model: {settings.default_model} @ {settings.api_base}")
    typer.echo(f"API Key: {settings.masked_api_key}")
    typer.echo(f"Billing provider: {provider.provider} (ready={provider.ready})")


@app.command("account-create")
def account_create(name: str, plan_tier: str = "free") -> None:
    storage = _storage()
    account_id = create_account(storage, name=name, plan_tier=plan_tier)
    typer.echo(f"Account ready: id={account_id} name={name} plan={plan_tier}")


@app.command("account-list")
def account_list() -> None:
    storage = _storage()
    rows = list_accounts(storage)
    if not rows:
        typer.echo("No accounts")
        return
    for r in rows:
        typer.echo(f"[{r['id']}] {r['name']} | plan={r['plan_tier']}")


@app.command("account-set-plan")
def account_set_plan(account_id: int, plan_tier: str) -> None:
    storage = _storage()
    set_account_plan(storage, account_id=account_id, plan_tier=plan_tier)
    typer.echo(f"Updated account {account_id} to plan={plan_tier}")


@app.command("import-leads")
def import_leads(csv_path: str) -> None:
    storage = _storage()
    try:
        inserted = import_leads_from_csv(storage, csv_path=csv_path)
    except RuntimeError as exc:
        _fail(str(exc))
    typer.echo(f"Imported leads: {inserted}")


@app.command("plan-campaign")
def plan_campaign(
    name: str,
    offer: str,
    tone: str = "professional",
    goal: str = "book discovery call",
    account_id: Optional[int] = typer.Option(None, "--account-id"),
) -> None:
    storage = _storage()
    try:
        campaign_id, plan, resolved_account_id = plan_campaign_service(
            storage,
            settings,
            name=name,
            offer=offer,
            tone=tone,
            goal=goal,
            account_id=account_id,
        )
    except RuntimeError as exc:
        _fail(str(exc))

    typer.echo(f"Campaign planned: id={campaign_id}, strategies={len(plan.strategies)}, account_id={resolved_account_id}")


@app.command("generate-drafts")
def generate_drafts(
    campaign_id: int,
    mode: str = "review",
    account_id: Optional[int] = typer.Option(None, "--account-id"),
) -> None:
    storage = _storage()
    try:
        drafts, resolved_account_id = generate_drafts_service(
            storage,
            settings,
            campaign_id=campaign_id,
            mode=mode,
            account_id=account_id,
        )
    except RuntimeError as exc:
        _fail(str(exc))

    typer.echo(f"Generated drafts: {len(drafts)} (mode={mode}, account_id={resolved_account_id})")


@app.command("review")
def review(campaign_id: int) -> None:
    storage = _storage()
    rows = list_drafts(storage, campaign_id=campaign_id)
    if not rows:
        _fail("No drafts found")

    for row in rows:
        typer.echo(
            f"[{row['id']}] {row['company']} | {row['status']} | {row['strategy_angle']} | variant={row['variant']}"
        )
        if row["risk_flags"]:
            typer.echo(f"  risk: {row['risk_flags']}")


@app.command("export")
def export(campaign_id: int, output_path: str = "./drafts_export.csv") -> None:
    storage = _storage()
    try:
        export_drafts(storage, campaign_id=campaign_id, output_path=output_path)
    except RuntimeError as exc:
        _fail(str(exc))
    typer.echo(f"Exported to {output_path}")


@app.command("import-replies")
def import_replies(campaign_id: int, csv_path: str) -> None:
    storage = _storage()
    try:
        imported = import_replies_from_csv(storage, campaign_id=campaign_id, csv_path=csv_path)
    except RuntimeError as exc:
        _fail(str(exc))
    typer.echo(f"Imported replies: {imported}")


@app.command("classify-replies")
def classify_replies(campaign_id: int, model: str = "rules") -> None:
    storage = _storage()
    try:
        updated = classify_replies_service(storage, settings, campaign_id=campaign_id, model=model)
    except RuntimeError as exc:
        _fail(str(exc))

    typer.echo(f"Classified replies: {updated} (model={model})")


@app.command("reply-stats")
def reply_stats(campaign_id: int) -> None:
    storage = _storage()
    rows = reply_stats_service(storage, campaign_id=campaign_id)
    if not rows:
        typer.echo("No reply stats")
        return
    for row in rows:
        typer.echo(f"intent={row['intent']} variant={row['variant']} total={row['total']}")


@app.command("stats")
def stats(account_id: Optional[int] = typer.Option(None, "--account-id")) -> None:
    storage = _storage()
    resolved_account_id, month, usage, plan, limit = stats_snapshot(storage, settings, account_id=account_id)
    if not usage:
        typer.echo(f"No usage for {month} (account_id={resolved_account_id}, plan={plan}, limit={limit})")
        return
    typer.echo(
        f"account_id={resolved_account_id} plan={plan} limit={limit} month={usage['month_key']} "
        f"leads_generated={usage['leads_generated']} token_in={usage['token_input']} token_out={usage['token_output']}"
    )


@app.command("import-leads-dedup")
def import_leads_dedup(csv_path: str) -> None:
    from agent_app.services import import_leads_from_bytes_dedup
    from pathlib import Path
    storage = _storage()
    path = Path(csv_path)
    if not path.exists():
        _fail(f"CSV not found: {csv_path}")
    csv_bytes = path.read_bytes()
    inserted, skipped = import_leads_from_bytes_dedup(storage, csv_bytes=csv_bytes)
    typer.echo(f"Imported: {inserted}, Skipped (duplicates): {skipped}")


@app.command("list-leads")
def list_leads_cmd(search: str = "", limit: int = 20) -> None:
    storage = _storage()
    rows = storage.list_leads_paged(offset=0, limit=limit, search=search)
    if not rows:
        typer.echo("No leads found")
        return
    for r in rows:
        typer.echo(f"[{r['id']}] {r['company']} | {r['industry'] or '-'} | {r['city'] or '-'} | {r['email'] or '-'}")


@app.command("delete-lead")
def delete_lead_cmd(lead_id: int) -> None:
    storage = _storage()
    storage.delete_lead(lead_id)
    typer.echo(f"Deleted lead {lead_id}")


@app.command("auto-process-replies")
def auto_process(campaign_id: int) -> None:
    from agent_app.services import auto_process_replies
    storage = _storage()
    try:
        actions = auto_process_replies(storage, settings, campaign_id=campaign_id)
    except RuntimeError as exc:
        _fail(str(exc))
    typer.echo(f"Processed {len(actions)} reply actions")


@app.command("signal-scan")
def signal_scan(target_name: Optional[str] = typer.Option(None, "--target")) -> None:
    import asyncio
    import json as _json
    from agent_app.schemas import SignalTarget
    from agent_app.signals import check_all_signals
    storage = _storage()
    rows = storage.list_signal_targets()
    targets = [
        SignalTarget(id=int(t["id"]), name=t["name"], type=t["type"],
                     keywords=_json.loads(t["keywords"]) if t["keywords"] else [],
                     is_active=bool(t["is_active"]))
        for t in rows
    ]
    if target_name:
        targets = [t for t in targets if t.name == target_name]
    if not targets:
        _fail("No targets found")
    alerts = asyncio.run(check_all_signals(targets))
    if alerts:
        storage.insert_signal_alerts(alerts)
    typer.echo(f"Scan complete: {len(alerts)} signals found")


@app.command("user-create")
def user_create(username: str, password: str, role: str = "sales", display_name: str = "") -> None:
    storage = _storage()
    uid = storage.create_user(username, password, display_name or username, role)
    typer.echo(f"User created: id={uid} username={username} role={role}")


if __name__ == "__main__":
    app()
