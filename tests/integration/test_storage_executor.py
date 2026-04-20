import json

from agent_app.executor import Executor
from agent_app.schemas import Campaign, Lead, StrategyPlan
from agent_app.storage import Storage


def test_storage_and_executor_flow(tmp_path):
    db = tmp_path / "flow.db"
    storage = Storage(str(db))
    storage.init_db()

    account_id = storage.ensure_default_account("default")
    campaign_id = storage.insert_campaign(
        Campaign(name="C1", offer="CRO audit", tone="professional", goal="book call", account_id=account_id),
        account_id=account_id,
    )
    storage.insert_leads([
        Lead(company="Acme", website="", industry="SaaS", pain_point="low signup", notes=""),
    ])
    leads_rows = storage.list_leads()
    leads = [Lead(id=int(r["id"]), company=r["company"], website=r["website"] or "", industry=r["industry"] or "", pain_point=r["pain_point"] or "", notes=r["notes"] or "") for r in leads_rows]

    plan = StrategyPlan(
        campaign_name="C1",
        segment_summary="single",
        strategies=[{"company": "Acme", "angle": "problem-led", "reason": "fit", "follow_up_days": [3, 7]}],
    )
    storage.insert_plan(campaign_id, plan.model_dump_json())
    loaded = storage.latest_plan_json(campaign_id)
    assert loaded is not None
    assert json.loads(loaded)["campaign_name"] == "C1"

    result = Executor().run_campaign(campaign_id, Campaign(name="C1", offer="CRO audit", tone="professional", goal="book call", account_id=account_id), leads, plan)
    drafts = result[0]
    assert len(drafts) == 1
    assert drafts[0].variant in {"A", "B"}
    assert drafts[0].ab_test_id == f"cmp-{campaign_id}"

    draft_id = storage.insert_draft(drafts[0])
    assert draft_id > 0

    stored_rows = storage.list_drafts(campaign_id)
    assert stored_rows
    assert str(stored_rows[0]["variant"]) in {"A", "B"}
