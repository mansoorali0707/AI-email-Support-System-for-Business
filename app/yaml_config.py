"""Loads and validates the YAML files in config/."""

from functools import lru_cache
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field

from app.config import CONFIG_DIR


class TriageConfig(BaseModel):
    categories: dict[str, str]
    urgency_signals: dict[str, str]
    priority: dict[str, Any]
    sla_minutes: dict[str, int]
    escalation: dict[str, Any]
    drafting: dict[str, Any]


class RoutingRule(BaseModel):
    name: str
    when: dict[str, Any] = Field(default_factory=dict)
    then: dict[str, Any]


class OAuth2Config(BaseModel):
    grant: Literal["client_credentials", "refresh_token"]
    token_url: str
    client_id: str
    client_secret_env: str
    refresh_token_env: Optional[str] = None
    scope: Optional[str] = None


class ServerConfig(BaseModel):
    host: str
    port: int
    username: str
    auth: Literal["password", "oauth2"] = "password"
    password_env: Optional[str] = None
    oauth2: Optional[OAuth2Config] = None
    folder: str = "INBOX"       # IMAP only
    starttls: bool = True       # SMTP only (port 465 uses implicit TLS)


class MailboxConfig(BaseModel):
    name: str
    address: str
    display_name: Optional[str] = None
    imap: Optional[ServerConfig] = None
    smtp: Optional[ServerConfig] = None


def _load(name: str) -> dict:
    path = CONFIG_DIR / name
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache
def triage_config() -> TriageConfig:
    return TriageConfig(**_load("triage.yaml"))


@lru_cache
def routing_rules() -> list[RoutingRule]:
    return [RoutingRule(**r) for r in _load("routing_rules.yaml").get("rules", [])]


@lru_cache
def mailboxes() -> list[MailboxConfig]:
    return [MailboxConfig(**m) for m in _load("mailboxes.yaml").get("mailboxes", [])]


def mailbox_by_name(name: Optional[str]) -> Optional[MailboxConfig]:
    if not name:
        return None
    return next((m for m in mailboxes() if m.name == name), None)


def mailbox_addresses() -> set[str]:
    return {m.address.lower() for m in mailboxes()}
