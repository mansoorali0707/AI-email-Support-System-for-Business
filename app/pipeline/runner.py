"""Runs the triage pipeline for one inbound message.

LLM calls happen outside DB transactions, so slow model responses never hold locks:
  A. load + prefilter            (short transaction)
  B. classify                    (LLM, no transaction)
  C. score, route, SLA, escalate (short transaction)
  D. draft reply                 (LLM, no transaction)
  E. save draft                  (short transaction)
"""

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Optional

from sqlalchemy import select

from app import notify
from app.config import get_settings
from app.db import session_scope
from app.llm import prompts
from app.models import (
    Classification, Customer, Draft, DraftStatus, Message, Ticket, TicketStatus, log_event, utcnow,
)
from app.pipeline import classify as classify_mod
from app.pipeline.draft import generate_draft, should_draft
from app.pipeline.escalate import as_utc, escalate_now, immediate_reason, sla_due
from app.pipeline.prefilter import auto_reply_reason, redact
from app.pipeline.priority import rank, score_ticket
from app.pipeline.route import route
from app.yaml_config import triage_config

log = logging.getLogger(__name__)


@dataclass
class _Ctx:
    ticket_id: int
    message_id: int
    subject: str = ""
    body: str = ""
    history: list[str] = field(default_factory=list)
    is_followup: bool = False
    repeat_contact: bool = False


def _conversation(t: Ticket) -> list[str]:
    out = []
    for m in t.messages:
        who = "Customer" if m.direction == "in" else "Support"
        out.append(f"{who} ({as_utc(m.received_at):%Y-%m-%d %H:%M} UTC):\n{m.body_clean or m.body_text}")
    return out


def _load(ticket_id: int, message_id: int) -> Optional[_Ctx]:
    settings = get_settings()
    with session_scope() as s:
        t = s.get(Ticket, ticket_id)
        m = s.get(Message, message_id)
        if not t or not m or m.processed_at:
            return None  # deleted, or already processed (idempotent re-delivery)

        inbound = [x for x in t.messages if x.direction == "in"]
        ctx = _Ctx(ticket_id, message_id, subject=m.subject or t.subject)
        ctx.is_followup = len(inbound) > 1

        reason = auto_reply_reason(m)
        if reason:
            m.processed_at = utcnow()
            t.pipeline_status = "done"
            if ctx.is_followup:
                log_event(s, t.id, "auto_reply_ignored", {"reason": reason, "message_id": m.id})
            else:
                spam = reason in ("spam_header", "auth_fail")
                t.status = TicketStatus.SPAM if spam else TicketStatus.CLOSED
                t.category = "spam" if spam else "other"
                t.subcategory = reason
                t.confidence = 1.0
                t.summary = f"Filtered before AI: {reason}"
                log_event(s, t.id, "prefiltered", {"reason": reason})
            return None

        t.pipeline_status = "running"
        cust = s.scalars(select(Customer).where(Customer.email == t.customer_email)).first()
        t.customer_tier = cust.tier if cust else "free"
        if cust and cust.name and not t.customer_name:
            t.customer_name = cust.name

        window = timedelta(hours=int(triage_config().priority["repeat_contact_window_hours"]))
        prev = [x for x in inbound if x.id != m.id]
        ctx.repeat_contact = any(as_utc(m.received_at) - as_utc(p.received_at) <= window for p in prev)

        clean = m.body_clean or m.body_text
        prior = [p.body_clean or p.body_text for p in prev]
        ctx.body = redact(clean) if settings.redact_pii else clean
        ctx.history = [redact(h) for h in prior] if settings.redact_pii else prior
        return ctx


def _apply(ctx: _Ctx, result: Optional[classify_mod.ClassificationOut], attempts) -> bool:
    """Write classification, priority, routing, SLA and escalation. Returns True if a draft should be made."""
    settings = get_settings()
    with session_scope() as s:
        t = s.get(Ticket, ctx.ticket_id)
        m = s.get(Message, ctx.message_id)
        for a in attempts:
            s.add(Classification(
                ticket_id=t.id, message_id=m.id, provider=a.provider, model=a.model,
                prompt_version=prompts.CLASSIFY_VERSION, raw_output=a.raw, parsed=a.parsed,
                valid=a.valid, error=a.error, latency_ms=a.latency_ms,
            ))

        old_priority, old_team = t.priority, t.team
        if ctx.is_followup and t.status in (TicketStatus.REPLIED, TicketStatus.CLOSED):
            t.status = TicketStatus.OPEN
            log_event(s, t.id, "reopened", {"by": "customer_followup"})

        low_confidence = False
        if result is None:
            t.pipeline_error = (attempts[-1].error if attempts else "no attempts") or "invalid output"
            t.priority = t.priority or "P3"
            t.score_breakdown = [{"reason": "classification_failed_default", "points": 0}]
            t.status = TicketStatus.NEEDS_TRIAGE
            t.team = t.team or "support"
            log_event(s, t.id, "classification_failed", {"error": t.pipeline_error[:300]})
        else:
            t.category = result.category
            t.subcategory = result.subcategory or None
            t.confidence = result.confidence
            t.sentiment = result.sentiment
            t.urgency_signals = result.urgency_signals
            t.summary = result.summary
            t.language = result.language
            t.entities = result.entities.model_dump()
            t.pipeline_error = None

            pr = score_ticket(result.category, result.urgency_signals, result.sentiment, t.customer_tier, ctx.repeat_contact)
            # A follow-up never lowers priority an agent or the SLA job already raised.
            if ctx.is_followup and old_priority and rank(old_priority) < rank(pr.priority):
                t.score_breakdown = pr.breakdown + [{"reason": f"kept_previous:{old_priority}", "points": 0}]
            else:
                t.priority, t.score_breakdown = pr.priority, pr.breakdown
            t.score = pr.score
            log_event(s, t.id, "classified", {
                "category": t.category, "confidence": t.confidence, "priority": t.priority,
                "score": pr.score, "signals": t.urgency_signals,
            })
            low_confidence = result.confidence < settings.confidence_threshold

        # SLA clock restarts for every new customer message.
        t.first_response_at = None
        t.sla_due_at = sla_due(t.priority or "P3", m.received_at)

        cust = s.scalars(select(Customer).where(Customer.email == t.customer_email)).first()
        decision_notify: list[str] = []
        if result is not None and low_confidence:
            t.status = TicketStatus.NEEDS_TRIAGE
            t.team = t.team or "support"
            log_event(s, t.id, "needs_triage", {"confidence": t.confidence})
        elif result is not None:
            reroute = (
                not ctx.is_followup
                or t.team is None
                or (t.priority == "P1" and old_priority != "P1")
            )
            if reroute:
                d = route(s, t, cust)
                t.team, t.assignee_id, t.routing_rule = d.team, d.assignee_id, d.rule
                decision_notify = d.notify
                if d.status:
                    t.status = d.status
                elif t.status in (TicketStatus.NEW, TicketStatus.NEEDS_TRIAGE):
                    t.status = TicketStatus.OPEN
                log_event(s, t.id, "routed", {
                    "rule": d.rule, "team": d.team, "assignee_id": d.assignee_id, "previous_team": old_team,
                })
            elif t.status in (TicketStatus.NEW, TicketStatus.NEEDS_TRIAGE):
                t.status = TicketStatus.OPEN

        if t.status != TicketStatus.SPAM:
            reason = immediate_reason(t)
            already = (t.escalation_level or 0) > 0 and old_priority == t.priority
            if reason and not already:
                escalate_now(s, t, reason, page="pagerduty" in decision_notify or t.priority == "P1")
            elif "slack" in decision_notify:
                notify.slack(f"New {t.priority} {t.category} ticket #{t.id} for {t.team}: {t.summary}\n{notify.ticket_url(t.id)}")

        skip = should_draft(t) if t.status != TicketStatus.SPAM else "spam"
        if skip:
            log_event(s, t.id, "draft_skipped", {"reason": skip})
            m.processed_at = utcnow()
            t.pipeline_status = "done" if result is not None else "failed"
            return False
        return True


def _make_draft(ticket_id: int) -> tuple[Optional[Draft], Optional[str]]:
    """Generate a draft without holding a DB transaction during the LLM call."""
    with session_scope() as s:
        t = s.get(Ticket, ticket_id)
        if not t:
            return None, "ticket not found"
        conversation = _conversation(t)
        s.expunge(t)  # detached snapshot; attributes stay loaded (expire_on_commit=False)
    try:
        return generate_draft(t, conversation), None
    except Exception as exc:
        log.warning("ticket %s: draft failed: %s", ticket_id, exc)
        return None, str(exc)[:300]


def _store_draft(s, t: Ticket, d: Optional[Draft], error: Optional[str], regenerated: bool) -> None:
    if d is None:
        log_event(s, t.id, "draft_failed", {"error": error})
        return
    for old in t.drafts:
        if old.status == DraftStatus.PENDING:
            old.status = DraftStatus.SUPERSEDED
    s.add(d)
    if t.status in (TicketStatus.OPEN, TicketStatus.REPLIED):
        t.status = TicketStatus.PENDING_REVIEW
    log_event(s, t.id, "draft_created", {"sources": d.sources, "regenerated": regenerated})


def _save_draft(ctx: _Ctx, failed_ok: bool) -> None:
    d, error = _make_draft(ctx.ticket_id)
    with session_scope() as s:
        t = s.get(Ticket, ctx.ticket_id)
        m = s.get(Message, ctx.message_id)
        _store_draft(s, t, d, error, regenerated=False)
        m.processed_at = utcnow()
        t.pipeline_status = "done" if failed_ok else "failed"


def process_message(ticket_id: int, message_id: int) -> None:
    ctx = None
    try:
        ctx = _load(ticket_id, message_id)
        if ctx is None:
            return
        result, attempts = classify_mod.classify(ctx.subject, ctx.body, ctx.history)
        if _apply(ctx, result, attempts):
            _save_draft(ctx, failed_ok=result is not None)
    except Exception as exc:
        log.exception("pipeline failed for ticket %s message %s", ticket_id, message_id)
        with session_scope() as s:
            t = s.get(Ticket, ticket_id)
            if t:
                t.pipeline_status = "failed"
                t.pipeline_error = f"{type(exc).__name__}: {exc}"[:2000]
                if t.status == TicketStatus.NEW:
                    t.status = TicketStatus.NEEDS_TRIAGE
                    t.priority = t.priority or "P3"
                    t.sla_due_at = t.sla_due_at or sla_due("P3", utcnow())
                log_event(s, t.id, "pipeline_error", {"error": t.pipeline_error[:300]})
        raise


def regenerate_draft(ticket_id: int) -> None:
    """Called from the review UI: build a fresh draft for the current conversation."""
    d, error = _make_draft(ticket_id)
    with session_scope() as s:
        t = s.get(Ticket, ticket_id)
        if t:
            _store_draft(s, t, d, error, regenerated=True)
