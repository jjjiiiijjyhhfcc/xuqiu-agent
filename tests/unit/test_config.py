import os
from agent_app.config import Settings


def test_settings_loads():
    s = Settings()
    assert s.api_base
    assert s.api_key
    assert s.default_model


def test_settings_plan_limit():
    s = Settings()
    assert s.plan_limit("free") == s.plan_free_lead_limit
    assert s.plan_limit("pro") == s.plan_pro_lead_limit
    assert s.plan_limit("scale") == s.plan_scale_lead_limit
    assert s.plan_limit("unknown") == s.plan_free_lead_limit


def test_masked_key():
    s = Settings(api_key="sk-1234567890")
    assert s.masked_api_key.startswith("sk-")
    assert s.masked_api_key.endswith("7890")


def test_masked_key_short():
    s = Settings(api_key="short")
    assert s.masked_api_key == "***"


def test_using_default_key():
    s = Settings(api_key="")
    assert s.using_default_key is True
    s2 = Settings(api_key="sk-something-else-entirely-different")
    assert s2.using_default_key is False
