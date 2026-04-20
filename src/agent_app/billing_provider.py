from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from agent_app.config import Settings


@dataclass
class ProviderStatus:
    provider: str
    ready: bool
    message: str


class BillingProvider(Protocol):
    def status(self) -> ProviderStatus:
        ...


class NoopBillingProvider:
    def status(self) -> ProviderStatus:
        return ProviderStatus(provider="noop", ready=True, message="Noop billing provider active")


class StripeBillingProvider:
    def __init__(self, stripe_api_key: str, stripe_webhook_secret: str):
        self.stripe_api_key = stripe_api_key
        self.stripe_webhook_secret = stripe_webhook_secret

    def status(self) -> ProviderStatus:
        ready = bool(self.stripe_api_key and self.stripe_webhook_secret)
        if ready:
            return ProviderStatus(provider="stripe", ready=True, message="Stripe provider configured")
        return ProviderStatus(provider="stripe", ready=False, message="Stripe keys are missing")


def get_billing_provider(settings: Settings) -> BillingProvider:
    provider = (settings.billing_provider or "noop").lower().strip()
    if provider == "stripe":
        return StripeBillingProvider(
            stripe_api_key=settings.stripe_api_key,
            stripe_webhook_secret=settings.stripe_webhook_secret,
        )
    return NoopBillingProvider()
