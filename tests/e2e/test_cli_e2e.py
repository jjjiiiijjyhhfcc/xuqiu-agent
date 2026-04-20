import csv
import json
import subprocess
import sys
from pathlib import Path


def run_cli(args, cwd, env):
    cmd = [sys.executable, "-m", "agent_app.cli", *args]
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)


def test_cli_e2e(tmp_path):
    project = Path(__file__).resolve().parents[2]
    db_path = tmp_path / "e2e.db"
    csv_path = tmp_path / "leads.csv"
    replies_csv_path = tmp_path / "replies.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["company", "website", "industry", "pain_point", "notes"])
        writer.writerow(["Acme", "", "SaaS", "low trials", "normal"])

    env = dict(**__import__("os").environ)
    env["PYTHONPATH"] = str(project / "src")
    env["AGENT_DB_PATH"] = str(db_path)
    env["APP_ENV"] = "development"

    r1 = run_cli(["init"], str(project), env)
    assert r1.returncode == 0, r1.stderr

    r2 = run_cli(["import-leads", str(csv_path)], str(project), env)
    assert r2.returncode == 0, r2.stderr

    # Insert campaign+plan via storage fallback to avoid live LLM dependency in e2e
    from agent_app.schemas import Campaign, StrategyPlan
    from agent_app.storage import Storage

    st = Storage(str(db_path))
    st.init_db()
    account_id = st.ensure_default_account("default")
    campaign_id = st.insert_campaign(Campaign(name="e2e", offer="audit", tone="professional", goal="book call", account_id=account_id), account_id=account_id)
    plan = StrategyPlan(
        campaign_name="e2e",
        segment_summary="single",
        strategies=[{"company": "Acme", "angle": "problem-led", "reason": "fit", "follow_up_days": [3, 7]}],
    )
    st.insert_plan(campaign_id, plan.model_dump_json())

    r3 = run_cli(["generate-drafts", str(campaign_id), "--mode", "review", "--account-id", str(account_id)], str(project), env)
    assert r3.returncode == 0, r3.stderr

    export_path = tmp_path / "out.csv"
    r4 = run_cli(["export", str(campaign_id), "--output-path", str(export_path)], str(project), env)
    assert r4.returncode == 0, r4.stderr
    assert export_path.exists()

    rows = st.list_drafts(campaign_id)
    assert rows
    lead_id = int(rows[0]["lead_id"])
    draft_id = int(rows[0]["id"])

    with replies_csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["lead_id", "draft_id", "reply_text"])
        writer.writerow([lead_id, draft_id, "Please unsubscribe me"])

    r5 = run_cli(["import-replies", str(campaign_id), str(replies_csv_path)], str(project), env)
    assert r5.returncode == 0, r5.stderr

    r6 = run_cli(["classify-replies", str(campaign_id), "--model", "rules"], str(project), env)
    assert r6.returncode == 0, r6.stderr

    r7 = run_cli(["reply-stats", str(campaign_id)], str(project), env)
    assert r7.returncode == 0, r7.stderr
    assert "unsubscribe" in r7.stdout

    r8 = run_cli(["stats", "--account-id", str(account_id)], str(project), env)
    assert r8.returncode == 0, r8.stderr
