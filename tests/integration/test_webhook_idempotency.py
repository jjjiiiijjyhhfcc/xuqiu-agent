from __future__ import annotations

from agent_app.config import Settings
from agent_app.storage import Storage
from agent_app.webhooks import apply_stripe_event


def test_webhook_event_idempotency_and_status(tmp_path):
    db = tmp_path / "idem.db"
    storage = Storage(str(db))
    storage.init_db()

    account_id = storage.get_or_create_account("acme", plan_tier="free")
    storage.set_account_billing(account_id, customer_id="cus_idem", subscription_id="")

    settings = Settings(
        agent_db_path=str(db),
        stripe_webhook_secret="whsec_test",
        stripe_price_id_pro="price_pro",
    )

    event = {
        "id": "evt_idem_1",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "id": "sub_idem_1",
                "customer": "cus_idem",
                "items": {"data": [{"price": {"id": "price_pro"}}]},
            }
        },
    }

    first = apply_stripe_event(storage, settings, event)
    second = apply_stripe_event(storage, settings, event)

    assert first == "processed"
    assert second == "duplicate"

    row = storage.get_webhook_event("evt_idem_1")
    assert row is not None
    assert str(row["status"]) == "processed"

    cur = storage.conn.cursor()
    count = cur.execute("SELECT COUNT(*) FROM stripe_webhook_events WHERE event_id = ?", ("evt_idem_1",)).fetchone()
    assert count is not None
    assert int(count[0]) == 1
