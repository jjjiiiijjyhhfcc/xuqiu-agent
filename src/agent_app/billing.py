from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from agent_app.config import Settings
from agent_app.storage import Storage


class BillingGuard:
    def __init__(self, settings: Settings, storage: Storage):
        self.settings = settings
        self.storage = storage

    def month_key(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def assert_can_generate(self, account_id: int, requested_leads: int) -> None:
        month = self.month_key()
        row = self.storage.get_usage(account_id, month)
        used = int(row["leads_generated"]) if row else 0
        tier = self.storage.get_account_plan(account_id)
        limit = self.settings.plan_limit(tier)
        if used + requested_leads > limit:
            raise RuntimeError(f"Monthly lead limit exceeded for plan '{tier}' ({used}/{limit}). Upgrade required.")

    def record_generation(self, account_id: int, leads_generated: int, token_input: int, token_output: int) -> None:
        self.storage.update_usage(account_id, self.month_key(), leads_generated, token_input, token_output)

    def record_tokens(self, account_id: int, token_input: int, token_output: int) -> None:
        self.storage.update_usage(account_id, self.month_key(), 0, token_input, token_output)


def get_default_account_id(storage: Storage, settings: Settings) -> int:
    return storage.ensure_default_account(settings.default_account_name)


def record_llm_usage(storage: Storage, settings: Settings, token_input: int, token_output: int,
                     account_id: Optional[int] = None) -> None:
    if token_input <= 0 and token_output <= 0:
        return
    resolved = account_id if account_id is not None else get_default_account_id(storage, settings)
    guard = BillingGuard(settings, storage)
    guard.record_tokens(resolved, token_input, token_output)
