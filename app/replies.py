"""Sends a human-approved reply and records it on the ticket."""

import logging

from app.db import session_scope
from app.mail.parse import message_ids_in
from app.mail.smtp_sender import OutgoingEmail, send_email
from app.models import Draft, DraftStatus, Message, Ticket, TicketStatus, log_event, utcnow
from app.yaml_config import mailbox_by_name

log = logging.getLogger(__name__)


def reply_subject(t: Ticket) -> str:
    subject = t.subject or "Your request"
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    tag = f"[#{t.id}]"
    return subject if tag in subject else f"{subject} {tag}"


def send_draft(draft_id: int) -> None:
    with session_scope() as s:
        d = s.get(Draft, draft_id)
        if not d or d.status != DraftStatus.SENDING:
            return
        t = d.ticket
        last_in = next((m for m in reversed(t.messages) if m.direction == "in"), None)
        refs = message_ids_in(last_in.references) + [last_in.external_id] if last_in else []
        out = OutgoingEmail(
            to_email=t.customer_email,
            to_name=t.customer_name,
            subject=reply_subject(t),
            body=d.final_text or d.text,
            in_reply_to=last_in.external_id if last_in else None,
            references=refs,
        )
        mailbox = mailbox_by_name(t.mailbox)
        ticket_id, reviewer_id = t.id, d.reviewer_id

    try:
        msg_id = send_email(out, mailbox)
    except Exception as exc:
        log.exception("ticket %s: sending reply failed", ticket_id)
        with session_scope() as s:
            d = s.get(Draft, draft_id)
            d.status = DraftStatus.SEND_FAILED
            d.send_error = f"{type(exc).__name__}: {exc}"[:1000]
            log_event(s, ticket_id, "reply_failed", {"draft_id": draft_id, "error": d.send_error[:300]})
        return

    with session_scope() as s:
        d = s.get(Draft, draft_id)
        t = s.get(Ticket, ticket_id)
        d.status = DraftStatus.SENT
        d.send_error = None
        s.add(Message(
            ticket_id=t.id,
            direction="out",
            source="smtp",
            external_id=msg_id,
            from_email=(mailbox.address if mailbox else "support"),
            to_email=t.customer_email,
            subject=out.subject,
            body_text=out.body,
            body_clean=out.body,
            content_hash=f"out-{msg_id}"[:64],
            processed_at=utcnow(),
            sent_by_id=reviewer_id,
        ))
        now = utcnow()
        t.first_response_at = now
        t.sla_due_at = None
        if t.status != TicketStatus.CLOSED:
            t.status = TicketStatus.REPLIED
        log_event(s, t.id, "reply_sent", {
            "draft_id": d.id, "ai_draft": d.prompt_version != "manual", "edited": d.edited,
        }, actor=d.reviewer.email if d.reviewer else "system")
