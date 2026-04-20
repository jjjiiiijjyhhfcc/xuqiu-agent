from __future__ import annotations

from agent_app.billing_provider import get_billing_provider
from agent_app.config import Settings


def test_noop_provider_status():
    s = Settings(billing_provider="noop")
    status = get_billing_provider(s).status()
    assert status.provider == "noop"
    assert status.ready is True


def test_stripe_provider_status_not_ready_without_keys():
    s = Settings(billing_provider="stripe", stripe_api_key="", stripe_webhook_secret="")
    status = get_billing_provider(s).status()
    assert status.provider == "stripe"
    assert status.ready is False


def test_stripe_provider_status_ready_with_keys():
    s = Settings(billing_provider="stripe", stripe_api_key="k", stripe_webhook_secret="w")
    status = get_billing_provider(s).status()
    assert status.provider == "stripe"
    assert status.ready is True
