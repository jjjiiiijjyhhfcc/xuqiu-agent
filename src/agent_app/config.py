from __future__ import annotations

import os
import secrets
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    api_key: str = os.getenv("API_KEY", "")
    api_base: str = os.getenv("API_BASE", "https://resonance.fun/v1")
    default_model: str = Field(default=os.getenv("MODEL", "mimo-v2-pro"), validation_alias="MODEL")
    app_env: str = os.getenv("APP_ENV", "development")
    agent_db_path: str = os.getenv("AGENT_DB_PATH", "./data/agent.db")

    billing_provider: str = os.getenv("BILLING_PROVIDER", "noop")
    default_account_name: str = os.getenv("DEFAULT_ACCOUNT_NAME", "default")

    plan_free_lead_limit: int = int(os.getenv("PLAN_FREE_LEAD_LIMIT", "50"))
    plan_pro_lead_limit: int = int(os.getenv("PLAN_PRO_LEAD_LIMIT", "500"))
    plan_scale_lead_limit: int = int(os.getenv("PLAN_SCALE_LEAD_LIMIT", "5000"))

    stripe_api_key: str = os.getenv("STRIPE_API_KEY", "")
    stripe_webhook_secret: str = os.getenv("STRIPE_WEBHOOK_SECRET", "")
    stripe_price_id_pro: str = os.getenv("STRIPE_PRICE_ID_PRO", "")
    stripe_price_id_scale: str = os.getenv("STRIPE_PRICE_ID_SCALE", "")

    secret_key: str = os.getenv("SECRET_KEY", secrets.token_hex(32))
    registration_mode: str = os.getenv("REGISTRATION_MODE", "open")
    login_max_attempts: int = int(os.getenv("LOGIN_MAX_ATTEMPTS", "5"))
    login_lockout_minutes: int = int(os.getenv("LOGIN_LOCKOUT_MINUTES", "15"))

    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = int(os.getenv("SMTP_PORT", "587"))
    smtp_user: str = os.getenv("SMTP_USER", "")
    smtp_password: str = os.getenv("SMTP_PASSWORD", "")
    smtp_from_name: str = os.getenv("SMTP_FROM_NAME", "Sales Copilot")
    smtp_from_email: str = os.getenv("SMTP_FROM_EMAIL", "")
    smtp_use_tls: bool = os.getenv("SMTP_USE_TLS", "true").lower() in ("true", "1", "yes")
    email_rate_limit: float = float(os.getenv("EMAIL_RATE_LIMIT", "2.0"))
    email_batch_size: int = int(os.getenv("EMAIL_BATCH_SIZE", "50"))
    email_unsubscribe_url: str = os.getenv("EMAIL_UNSUBSCRIBE_URL", "")

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host and self.smtp_user and self.smtp_from_email)

    @field_validator("app_env")
    @classmethod
    def validate_env(cls, value: str) -> str:
        lowered = value.lower().strip()
        if lowered not in {"development", "production", "test"}:
            raise ValueError("APP_ENV must be development|production|test")
        return lowered

    @field_validator("billing_provider")
    @classmethod
    def validate_provider(cls, value: str) -> str:
        lowered = value.lower().strip()
        if lowered not in {"noop", "stripe"}:
            raise ValueError("BILLING_PROVIDER must be noop|stripe")
        return lowered

    @field_validator("registration_mode")
    @classmethod
    def validate_registration(cls, value: str) -> str:
        lowered = value.lower().strip()
        if lowered not in {"open", "invite_only", "closed"}:
            raise ValueError("REGISTRATION_MODE must be open|invite_only|closed")
        return lowered

    def ensure_paths(self) -> None:
        db_path = Path(self.agent_db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def using_default_key(self) -> bool:
        return not self.api_key

    @property
    def masked_api_key(self) -> str:
        if len(self.api_key) < 8:
            return "***"
        return f"{self.api_key[:3]}...{self.api_key[-4:]}"

    def plan_limit(self, tier: str) -> int:
        normalized = (tier or "free").strip().lower()
        if normalized == "pro":
            return self.plan_pro_lead_limit
        if normalized == "scale":
            return self.plan_scale_lead_limit
        return self.plan_free_lead_limit



settings = Settings()
