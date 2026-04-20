import pytest

from agent_app.billing import BillingGuard
from agent_app.config import Settings
from agent_app.storage import Storage


def test_billing_limit_enforced(tmp_path):
    db = tmp_path / "t.db"
    storage = Storage(str(db))
    storage.init_db()
    account_id = storage.ensure_default_account("default")

    settings = Settings(plan_free_lead_limit=2, agent_db_path=str(db))
    guard = BillingGuard(settings, storage)
    guard.record_generation(account_id, 2, 0, 0)

    with pytest.raises(RuntimeError):
        guard.assert_can_generate(account_id, 1)
