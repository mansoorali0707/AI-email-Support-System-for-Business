from functools import lru_cache
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
KB_DIR = ROOT_DIR / "kb"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", extra="ignore")

    app_env: str = "dev"
    secret_key: str = "dev-insecure-change-me"
    base_url: str = "http://localhost:8000"

    database_url: str = f"sqlite:///{(ROOT_DIR / 'triage.db').as_posix()}"
    redis_url: str = "redis://localhost:6379/0"
    task_mode: str = "inline"  # inline | celery

    llm_provider: str = "fake"  # fake | openai | anthropic
    llm_api_key: str = ""
    llm_model: str = ""
    llm_base_url: str = ""
    llm_send_temperature: bool = True
    llm_timeout_seconds: float = 60.0
    confidence_threshold: float = 0.7
    redact_pii: bool = True

    imap_poll_interval_seconds: int = 60
    imap_initial_lookback_days: int = 1
    sla_check_interval_seconds: int = 300
    inbound_webhook_secret: str = ""
    contact_form_allowed_origins: str = ""
    contact_form_rate_limit_per_hour: int = 10

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = "support@example.com"
    smtp_starttls: bool = True

    slack_webhook_url: str = ""
    pagerduty_routing_key: str = ""

    @property
    def is_prod(self) -> bool:
        return self.app_env.lower() == "prod"

    @property
    def allowed_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.contact_form_allowed_origins.split(",") if o.strip()]

    @model_validator(mode="after")
    def _check(self) -> "Settings":
        if self.task_mode not in {"inline", "celery"}:
            raise ValueError("TASK_MODE must be 'inline' or 'celery'")
        if self.llm_provider not in {"fake", "openai", "anthropic"}:
            raise ValueError("LLM_PROVIDER must be fake, openai or anthropic")
        if self.llm_provider != "fake" and not self.llm_model:
            raise ValueError("LLM_MODEL is required when LLM_PROVIDER is not 'fake'")
        if self.is_prod:
            if self.secret_key.startswith("dev-") or len(self.secret_key) < 32:
                raise ValueError("Set a strong SECRET_KEY (32+ chars) in prod")
            if not self.inbound_webhook_secret:
                raise ValueError("INBOUND_WEBHOOK_SECRET is required in prod")
            if self.llm_provider == "fake":
                raise ValueError("LLM_PROVIDER=fake is not allowed in prod")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
