"""Stores a normalized message: dedupe, thread matching, ticket creation, then queues the pipeline."""

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

from sqlalchemy import select

from app.db import session_scope
from app.mail.parse import NormalizedMessage, message_ids_in, normalize_subject
from app.models import Message, Ticket, log_event, utcnow
from app.yaml_config import mailbox_addresses

log = logging.getLogger(__name__)

DUPLICATE_WINDOW = timedelta(hours=24)


@dataclass
class IngestResult:
    ticket_id: Optional[int]
    message_id: Optional[int]
    status: str  # created | appended | duplicate | ignored


def _find_thread(s, nm: NormalizedMessage) -> Optional[Ticket]:
    # 1. Explicit "[#123]" reference in the subject, only if it belongs to the same sender.
    if nm.ticket_ref:
        t = s.get(Ticket, nm.ticket_ref)
        if t and t.customer_email.lower() == nm.from_email.lower():
            return t
    # 2. In-Reply-To / References pointing at a message we stored or sent.
    ids = message_ids_in(nm.in_reply_to, nm.references)
    if ids:
        m = s.scalars(select(Message).where(Message.external_id.in_(ids)).order_by(Message.id.desc())).first()
        if m:
            return m.ticket
    return None


def ingest_message(nm: NormalizedMessage) -> IngestResult:
    from app.tasks import enqueue_pipeline

    if not nm.from_email or "@" not in nm.from_email:
        log.info("ignoring message without a valid sender: %s", nm.external_id)
        return IngestResult(None, None, "ignored")
    if nm.from_email.lower() in mailbox_addresses():
        # Our own outgoing mail (e.g. a BCC or a send landing in the inbox). Prevents reply loops.
        return IngestResult(None, None, "ignored")

    with session_scope() as s:
        existing = s.scalars(select(Message).where(Message.external_id == nm.external_id)).first()
        if existing:
            return IngestResult(existing.ticket_id, existing.id, "duplicate")

        content_hash = nm.content_hash
        dup = s.scalars(
            select(Message).where(
                Message.content_hash == content_hash,
                Message.received_at >= utcnow() - DUPLICATE_WINDOW,
            )
        ).first()
        if dup:
            log_event(s, dup.ticket_id, "duplicate_ignored", {"external_id": nm.external_id, "source": nm.source})
            return IngestResult(dup.ticket_id, dup.id, "duplicate")

        ticket = _find_thread(s, nm)
        status = "appended"
        if ticket is None:
            status = "created"
            ticket = Ticket(
                subject=nm.subject or "(no subject)",
                customer_email=nm.from_email.lower(),
                customer_name=nm.from_name,
                source=nm.source,
                mailbox=nm.mailbox,
            )
            s.add(ticket)
            s.flush()
            log_event(s, ticket.id, "ticket_created", {"source": nm.source, "mailbox": nm.mailbox})

        msg = Message(
            ticket_id=ticket.id,
            direction="in",
            source=nm.source,
            external_id=nm.external_id,
            in_reply_to=nm.in_reply_to,
            references=nm.references,
            from_email=nm.from_email.lower(),
            from_name=nm.from_name,
            to_email=nm.to_email,
            subject=nm.subject,
            body_text=nm.body_text,
            body_clean=nm.body_clean,
            content_hash=content_hash,
            headers=nm.headers,
            received_at=nm.received_at,
        )
        s.add(msg)
        s.flush()
        ticket.pipeline_status = "pending"
        if status == "appended":
            log_event(s, ticket.id, "customer_followup", {"message_id": msg.id})
        ticket_id, message_id = ticket.id, msg.id

    enqueue_pipeline(ticket_id, message_id)
    return IngestResult(ticket_id, message_id, status)


__all__ = ["ingest_message", "IngestResult", "normalize_subject"]
