"""Step 7: immediate escalation, SLA deadlines and overdue bumps."""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select

from app import notify
from app.db import session_scope
from app.models import Ticket, TicketStatus, log_event, utcnow
from app.pipeline.priority import bump
from app.yaml_config import triage_config

log = logging.getLogger(__name__)


def as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite returns naive datetimes; everything in this app is stored as UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def sla_due(priority: str, start: datetime) -> datetime:
    minutes = int(triage_config().sla_minutes.get(priority, 1440))
    return as_utc(start) + timedelta(minutes=minutes)


def immediate_reason(t: Ticket) -> Optional[str]:
    cfg = triage_config().escalation
    hit = set(t.urgency_signals or []) & set(cfg.get("immediate_signals", []))
    if hit:
        return "signal:" + ",".join(sorted(hit))
    if t.customer_tier in cfg.get("vip_tiers", []) and t.sentiment in cfg.get("vip_sentiments", []):
        return f"vip_{t.sentiment}"
    if t.priority == "P1":
        return "priority:P1"
    return None


def escalate_now(s, t: Ticket, reason: str, page: bool) -> None:
    t.escalation_level = max(t.escalation_level or 0, 1)
    t.escalated_at = utcnow()
    text = (
        f":rotating_light: Ticket #{t.id} escalated ({reason}) "
        f"{t.priority} {t.category} from {t.customer_email}: {t.summary or t.subject}\n{notify.ticket_url(t.id)}"
    )
    notify.slack(text)
    if page:
        notify.pagerduty(t.id, f"[{t.priority}] #{t.id} {t.summary or t.subject}")
    log_event(s, t.id, "escalated", {"reason": reason, "paged": page})


def check_slas() -> int:
    """Bump overdue tickets one priority level and notify. Returns how many were bumped."""
    cfg = triage_config().escalation
    max_bumps = int(cfg.get("max_sla_bumps", 2))
    now = utcnow()
    count = 0
    with session_scope() as s:
        overdue = s.scalars(
            select(Ticket).where(
                Ticket.status.in_(TicketStatus.ACTIVE),
                Ticket.first_response_at.is_(None),
                Ticket.sla_due_at.is_not(None),
                Ticket.sla_due_at < now,
            )
        ).all()
        for t in overdue:
            bumps = sum(1 for e in t.events if e.type == "sla_breach")
            if bumps >= max_bumps:
                continue
            old = t.priority or "P3"
            new = bump(old)
            t.priority = new
            t.sla_due_at = sla_due(new, now)
            t.escalation_level = (t.escalation_level or 0) + 1
            t.escalated_at = now
            log_event(s, t.id, "sla_breach", {"from": old, "to": new, "bump": bumps + 1})
            notify.slack(
                f":hourglass: SLA breached on ticket #{t.id} ({old} -> {new}), team {t.team or '-'}, "
                f"assignee {t.assignee.email if t.assignee else 'unassigned'}\n{notify.ticket_url(t.id)}"
            )
            if new == "P1":
                notify.pagerduty(t.id, f"SLA breach [{new}] #{t.id} {t.summary or t.subject}")
            count += 1
    if count:
        log.info("SLA check: %d tickets bumped", count)
    return count
