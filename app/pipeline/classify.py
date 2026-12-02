"""Step 3: one LLM call that classifies the message and extracts key details."""

import logging
from dataclasses import dataclass
from typing import Optional

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.llm import prompts
from app.llm.client import LLMError, complete_json, parse_json
from app.yaml_config import triage_config

log = logging.getLogger(__name__)


class Entities(BaseModel):
    order_ids: list[str] = Field(default_factory=list)
    invoice_ids: list[str] = Field(default_factory=list)
    account_id: Optional[str] = None
    product: Optional[str] = None
    error_messages: list[str] = Field(default_factory=list)
    amounts: list[str] = Field(default_factory=list)
    dates: list[str] = Field(default_factory=list)
    requested_action: str = "other"


class ClassificationOut(BaseModel):
    category: str
    subcategory: str = ""
    confidence: float
    sentiment: str
    urgency_signals: list[str] = Field(default_factory=list)
    language: str = "en"
    summary: str = ""
    entities: Entities = Field(default_factory=Entities)

    @field_validator("category")
    @classmethod
    def _known_category(cls, v: str) -> str:
        if v not in triage_config().categories:
            raise ValueError(f"unknown category {v!r}")
        return v

    @field_validator("sentiment")
    @classmethod
    def _known_sentiment(cls, v: str) -> str:
        if v not in {"very_negative", "negative", "neutral", "positive"}:
            raise ValueError(f"unknown sentiment {v!r}")
        return v

    @field_validator("confidence")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return max(0.0, min(1.0, float(v)))

    @field_validator("urgency_signals")
    @classmethod
    def _known_signals(cls, v: list[str]) -> list[str]:
        known = triage_config().urgency_signals
        return sorted({s for s in v if s in known})


@dataclass
class Attempt:
    provider: str
    model: str
    raw: Optional[str]
    parsed: Optional[dict]
    valid: bool
    error: Optional[str]
    latency_ms: int


def classify(subject: str, body: str, history: list[str]) -> tuple[Optional[ClassificationOut], list[Attempt]]:
    """Classify with one retry on invalid output. Returns (result or None, attempts for the audit log)."""
    system = prompts.classify_system()
    user = prompts.classify_user(subject, body, history)
    schema = prompts.classify_schema()
    attempts: list[Attempt] = []

    for _ in range(2):
        try:
            res = complete_json(system, user, "classification", schema, max_tokens=800)
        except LLMError as exc:
            attempts.append(Attempt("?", "?", None, None, False, str(exc)[:1000], 0))
            continue
        try:
            data = parse_json(res.text)
            out = ClassificationOut(**data)
            attempts.append(Attempt(res.provider, res.model, res.text, out.model_dump(), True, None, res.latency_ms))
            return out, attempts
        except (ValueError, ValidationError, TypeError) as exc:
            attempts.append(Attempt(res.provider, res.model, res.text, None, False, str(exc)[:1000], res.latency_ms))
    return None, attempts
