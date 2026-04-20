from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from agent_app.config import Settings
from agent_app.storage import Storage
from agent_app.webhooks import apply_stripe_event, verify_stripe_signature


def test_apply_subscription_updated_sets_plan_and_billing(tmp_path):
    db = tmp_path / "webhook.db"
    storage = Storage(str(db))
    storage.init_db()

    account_id = storage.get_or_create_account("acme", plan_tier="free")
    storage.set_account_billing(account_id, customer_id="cus_1", subscription_id="")

    settings = Settings(
        agent_db_path=str(db),
        stripe_webhook_secret="whsec_test",
        stripe_price_id_pro="price_pro",
        stripe_price_id_scale="price_scale",
    )

    event = {
        "id": "evt_1",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "id": "sub_1",
                "customer": "cus_1",
                "items": {"data": [{"price": {"id": "price_pro"}}]},
            }
        },
    }

    result = apply_stripe_event(storage, settings, event)
    assert result == "processed"

    account = storage.get_account(account_id)
    assert account is not None
    assert str(account["plan_tier"]) == "pro"
    assert str(account["billing_subscription_id"]) == "sub_1"

    e = storage.get_webhook_event("evt_1")
    assert e is not None
    assert str(e["status"]) == "processed"
    assert json.loads(str(e["payload_json"]))["id"] == "evt_1"


def test_apply_duplicate_event_returns_duplicate(tmp_path):
    db = tmp_path / "webhook_dup.db"
    storage = Storage(str(db))
    storage.init_db()

    account_id = storage.get_or_create_account("acme", plan_tier="free")
    storage.set_account_billing(account_id, customer_id="cus_2", subscription_id="")

    settings = Settings(
        agent_db_path=str(db),
        stripe_webhook_secret="whsec_test",
        stripe_price_id_pro="price_pro",
    )

    event = {
        "id": "evt_dup",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "id": "sub_2",
                "customer": "cus_2",
                "items": {"data": [{"price": {"id": "price_pro"}}]},
            }
        },
    }

    assert apply_stripe_event(storage, settings, event) == "processed"
    assert apply_stripe_event(storage, settings, event) == "duplicate"


def test_verify_signature_uses_stripe_construct_event(monkeypatch):
    captured = {}

    class DummyWebhook:
        @staticmethod
        def construct_event(payload, sig_header, secret):
            captured["payload"] = payload
            captured["sig_header"] = sig_header
            captured["secret"] = secret
            return {"id": "evt_x", "type": "checkout.session.completed", "data": {"object": {}}}

    monkeypatch.setitem(sys.modules, "stripe", SimpleNamespace(Webhook=DummyWebhook))

    settings = Settings(stripe_webhook_secret="whsec_test")
    payload = b"{}"
    signature = "t=1,v1=abc"

    event = verify_stripe_signature(settings, payload, signature)
    assert event["id"] == "evt_x"
    assert captured["payload"] == payload
    assert captured["sig_header"] == signature
    assert captured["secret"] == "whsec_test"


def test_verify_signature_raises_on_bad_signature(monkeypatch):
    class DummyWebhook:
        @staticmethod
        def construct_event(payload, sig_header, secret):
            raise ValueError("bad signature")

    monkeypatch.setitem(sys.modules, "stripe", SimpleNamespace(Webhook=DummyWebhook))

    settings = Settings(stripe_webhook_secret="whsec_test")
    with pytest.raises(RuntimeError):
        verify_stripe_signature(settings, b"{}", "bad")
