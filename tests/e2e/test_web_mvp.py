from __future__ import annotations

import csv

from fastapi.testclient import TestClient

from agent_app.config import settings
from agent_app.schemas import Campaign, StrategyPlan
from agent_app.storage import Storage
from agent_app.web_app import app


def test_web_mvp_flow(tmp_path):
    db_path = tmp_path / "web.db"
    leads_csv_path = tmp_path / "leads.csv"
    replies_csv_path = tmp_path / "replies.csv"

    settings.agent_db_path = str(db_path)
    settings.app_env = "development"

    client = TestClient(app)

    r0 = client.get("/")
    assert r0.status_code == 200
    assert "仪表板" in r0.text

    r1 = client.post("/accounts", data={"name": "webacc", "plan_tier": "pro"}, follow_redirects=False)
    assert r1.status_code == 303

    r2 = client.get("/accounts")
    assert r2.status_code == 200
    assert "webacc" in r2.text

    with leads_csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["company", "website", "industry", "pain_point", "notes"])
        writer.writerow(["Acme", "", "SaaS", "low signup", "normal"])

    with leads_csv_path.open("rb") as f:
        r3 = client.post("/leads/import", files={"csv_file": ("leads.csv", f, "text/csv")})
    assert r3.status_code == 200
    assert "已导入线索" in r3.text

    st = Storage(str(db_path))
    st.init_db()
    account_id = st.get_or_create_account("webacc", plan_tier="pro")
    campaign_id = st.insert_campaign(
        Campaign(name="web-c1", offer="audit", tone="professional", goal="book call", account_id=account_id),
        account_id=account_id,
    )
    plan = StrategyPlan(
        campaign_name="web-c1",
        segment_summary="single",
        strategies=[{"company": "Acme", "angle": "problem-led", "reason": "fit", "follow_up_days": [3, 7]}],
    )
    st.insert_plan(campaign_id, plan.model_dump_json())

    r4 = client.post(
        f"/campaigns/{campaign_id}/generate",
        data={"mode": "review", "account_id": str(account_id)},
        follow_redirects=False,
    )
    assert r4.status_code == 303

    r5 = client.get(f"/campaigns/{campaign_id}/drafts")
    assert r5.status_code == 200
    assert "Acme" in r5.text

    r6 = client.get(f"/campaigns/{campaign_id}/export")
    assert r6.status_code == 200
    assert "text/csv" in (r6.headers.get("content-type") or "")
    assert "company,subject,first_touch" in r6.text

    rows = st.list_drafts(campaign_id)
    assert rows
    lead_id = int(rows[0]["lead_id"])
    draft_id = int(rows[0]["id"])

    with replies_csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["lead_id", "draft_id", "reply_text"])
        writer.writerow([lead_id, draft_id, "Please unsubscribe me"])

    with replies_csv_path.open("rb") as f:
        r7 = client.post(
            f"/campaigns/{campaign_id}/replies/import",
            files={"csv_file": ("replies.csv", f, "text/csv")},
            follow_redirects=False,
        )
    assert r7.status_code == 303

    r8 = client.post(f"/campaigns/{campaign_id}/replies/classify", data={"model": "rules"}, follow_redirects=False)
    assert r8.status_code == 303

    r9 = client.get(f"/campaigns/{campaign_id}/reply-stats")
    assert r9.status_code == 200
    assert "unsubscribe" in r9.text

    r10 = client.get(f"/stats?account_id={account_id}")
    assert r10.status_code == 200
    assert f"account_id={account_id}" in r10.text

    r11 = client.post("/webhooks/stripe", content=b"{}")
    assert r11.status_code == 400
