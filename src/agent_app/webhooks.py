from __future__ import annotations

import json
from typing import Any, Optional

from agent_app.config import Settings
from agent_app.storage import Storage


_ALLOWED_EVENT_TYPES = {
    "checkout.session.completed",
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
}


def _normalize_price_id(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("id") or "")
    return ""


def _extract_primary_price_id(obj: dict[str, Any]) -> str:
    items = (((obj.get("items") or {}).get("data")) or []) if isinstance(obj.get("items"), dict) else []
    if not items:
        return ""
    first = items[0] if isinstance(items[0], dict) else {}
    return _normalize_price_id(first.get("price"))


def _extract_customer_and_subscription(event_type: str, data_obj: dict[str, Any]) -> tuple[str, str]:
    customer = str(data_obj.get("customer") or "")
    subscription = ""

    if event_type == "checkout.session.completed":
        subscription = str(data_obj.get("subscription") or "")
    else:
        subscription = str(data_obj.get("id") or "")

    return customer, subscription


def _resolve_plan_for_event(settings: Settings, event_type: str, data_obj: dict[str, Any]) -> Optional[str]:
    if event_type == "customer.subscription.deleted":
        return "free"

    price_id = _extract_primary_price_id(data_obj)
    if not price_id:
        return None

    if settings.stripe_price_id_scale and price_id == settings.stripe_price_id_scale:
        return "scale"
    if settings.stripe_price_id_pro and price_id == settings.stripe_price_id_pro:
        return "pro"
    return None


def verify_stripe_signature(settings: Settings, payload: bytes, signature: str) -> dict[str, Any]:
    try:
        import stripe
    except Exception as exc:  # pragma: no cover
        raise RuntimeError("stripe package is required for webhook verification") from exc

    if not settings.stripe_webhook_secret:
        raise RuntimeError("STRIPE_WEBHOOK_SECRET is not configured")

    try:
        event = stripe.Webhook.construct_event(payload=payload, sig_header=signature, secret=settings.stripe_webhook_secret)
    except Exception as exc:
        raise RuntimeError(f"Invalid stripe signature: {exc}") from exc

    if isinstance(event, dict):
        return event
    if hasattr(event, "to_dict_recursive"):
        return event.to_dict_recursive()
    raise RuntimeError("Stripe webhook event format is invalid")


def process_stripe_webhook(storage: Storage, settings: Settings, payload: bytes, signature: str) -> str:
    event = verify_stripe_signature(settings, payload, signature)
    return apply_stripe_event(storage, settings, event)


def apply_stripe_event(storage: Storage, settings: Settings, event: dict[str, Any]) -> str:
    event_id = str(event.get("id") or "")
    event_type = str(event.get("type") or "")
    data_obj = ((event.get("data") or {}).get("object")) or {}

    if not event_id or not event_type or not isinstance(data_obj, dict):
        raise RuntimeError("Invalid stripe event payload")

    customer_id, subscription_id = _extract_customer_and_subscription(event_type, data_obj)
    inserted = storage.insert_webhook_event_if_new(
        event_id=event_id,
        event_type=event_type,
        customer_id=customer_id or None,
        subscription_id=subscription_id or None,
        payload_json=json.dumps(event, ensure_ascii=False),
    )
    if not inserted:
        return "duplicate"

    if event_type not in _ALLOWED_EVENT_TYPES:
        storage.mark_webhook_ignored(event_id)
        return "ignored"

    try:
        if not customer_id:
            storage.mark_webhook_ignored(event_id)
            return "ignored"

        account = storage.get_account_by_billing_customer_id(customer_id)
        if not account:
            storage.mark_webhook_ignored(event_id)
            return "ignored"

        plan = _resolve_plan_for_event(settings, event_type, data_obj)
        account_id = int(account["id"])

        storage.set_account_billing(account_id, customer_id=customer_id, subscription_id=subscription_id)
        if plan is not None:
            storage.set_account_plan(account_id, plan)

        storage.mark_webhook_processed(event_id)
        return "processed"
    except Exception as exc:
        storage.mark_webhook_failed(event_id, str(exc))
        raise
