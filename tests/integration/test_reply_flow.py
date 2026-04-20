from __future__ import annotations

from agent_app.reply_classifier import classify_reply
from agent_app.schemas import Campaign, Lead, Reply
from agent_app.storage import Storage


def test_reply_import_classify_stats_flow(tmp_path):
    db = tmp_path / "reply.db"
    storage = Storage(str(db))
    storage.init_db()

    account_id = storage.ensure_default_account("default")
    campaign_id = storage.insert_campaign(
        campaign=Campaign(name="c1", offer="audit", tone="professional", goal="book call", account_id=account_id),
        account_id=account_id,
    )
    storage.insert_leads([Lead(company="Acme")])
    lead_id = int(storage.list_leads()[0]["id"])

    reply_id = storage.insert_reply(
        Reply(campaign_id=campaign_id, lead_id=lead_id, draft_id=None, reply_text="Please unsubscribe me")
    )
    rows = storage.list_replies(campaign_id)
    assert len(rows) == 1

    intent, confidence, version = classify_reply(str(rows[0]["reply_text"]))
    storage.update_reply_classification(reply_id, intent, confidence, version)

    stats = storage.reply_stats(campaign_id)
    assert stats
    assert any(str(r["intent"]) == "unsubscribe" for r in stats)
