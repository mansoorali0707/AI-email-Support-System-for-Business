"""Step 6: draft a reply with retrieved KB articles. Drafts are never sent without human approval."""

import logging
from typing import Optional

from pydantic import BaseModel, ValidationError

from app import kb
from app.config import get_settings
from app.llm import prompts
from app.llm.client import LLMError, complete_json, parse_json
from app.models import Draft, DraftStatus, Ticket
from app.pipeline.prefilter import redact
from app.yaml_config import triage_config

log = logging.getLogger(__name__)


class DraftOut(BaseModel):
    reply: str
    used_sources: list[str] = []
    needs_clarification: bool = False


def should_draft(t: Ticket) -> Optional[str]:
    """Return a reason to skip drafting, or None to draft."""
    cfg = triage_config().drafting
    if t.category in cfg.get("skip_categories", []):
        return f"category:{t.category}"
    hit = set(t.urgency_signals or []) & set(cfg.get("skip_signals", []))
    if hit:
        return f"signal:{sorted(hit)[0]}"
    return None


def generate_draft(t: Ticket, conversation: list[str]) -> Draft:
    settings = get_settings()
    latest = conversation[-1] if conversation else ""
    query = f"{t.subject}\n{t.summary or ''}\n{latest[:2000]}"
    articles = kb.search(query, category=t.category, k=int(triage_config().drafting.get("kb_top_k", 3)))
    valid_ids = {a["id"] for a in articles}

    ticket_info = {
        "id": t.id,
        "customer_name": t.customer_name,
        "subject": t.subject,
        "category": t.category,
        "summary": t.summary,
        "language": t.language,
        "entities": t.entities,
        "customer_tier": t.customer_tier,
    }
    conv = [redact(c) for c in conversation] if settings.redact_pii else conversation
    user = prompts.draft_user(ticket_info, articles, conv)

    last_error = None
    for _ in range(2):
        try:
            res = complete_json(prompts.DRAFT_SYSTEM, user, "draft_reply", prompts.draft_schema(), max_tokens=1200)
            out = DraftOut(**parse_json(res.text))
            if not out.reply.strip():
                raise ValueError("empty reply")
            # Keep only sources that were actually provided (guards against hallucinated ids).
            sources = [sid for sid in out.used_sources if sid in valid_ids]
            return Draft(
                ticket_id=t.id,
                text=out.reply.strip(),
                sources=sources,
                status=DraftStatus.PENDING,
                prompt_version=prompts.DRAFT_VERSION,
            )
        except (LLMError, ValueError, ValidationError, TypeError) as exc:
            last_error = exc
            log.warning("ticket %s: draft attempt failed: %s", t.id, exc)
    raise RuntimeError(f"draft generation failed: {last_error}")
