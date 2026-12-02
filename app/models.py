from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TicketStatus:
    NEW = "new"                    # pipeline not finished yet
    NEEDS_TRIAGE = "needs_triage"  # low confidence / pipeline failed: a human must categorize
    OPEN = "open"                  # routed, waiting for a draft or an agent
    PENDING_REVIEW = "pending_review"  # draft ready for human review
    REPLIED = "replied"            # waiting on customer
    CLOSED = "closed"
    SPAM = "spam"

    ALL = [NEW, NEEDS_TRIAGE, OPEN, PENDING_REVIEW, REPLIED, CLOSED, SPAM]
    ACTIVE = [NEW, NEEDS_TRIAGE, OPEN, PENDING_REVIEW]


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    password_hash: Mapped[str] = mapped_column(String(255))
    team: Mapped[str] = mapped_column(String(64), index=True)
    role: Mapped[str] = mapped_column(String(16), default="agent")  # agent | admin
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    on_shift: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Customer(Base):
    """Local customer directory. Replace or sync from your CRM/billing system."""

    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[Optional[str]] = mapped_column(String(255))
    company: Mapped[Optional[str]] = mapped_column(String(255))
    tier: Mapped[str] = mapped_column(String(32), default="free")  # free | pro | enterprise
    arr: Mapped[float] = mapped_column(Float, default=0.0)
    account_owner_email: Mapped[Optional[str]] = mapped_column(String(255))


class Ticket(Base):
    __tablename__ = "tickets"

    id: Mapped[int] = mapped_column(primary_key=True)
    subject: Mapped[str] = mapped_column(String(998), default="")
    customer_email: Mapped[str] = mapped_column(String(255), index=True)
    customer_name: Mapped[Optional[str]] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(32))  # imap | webhook | form
    mailbox: Mapped[Optional[str]] = mapped_column(String(64))  # mailbox name used for replies
    status: Mapped[str] = mapped_column(String(32), default=TicketStatus.NEW, index=True)

    pipeline_status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|running|done|failed
    pipeline_error: Mapped[Optional[str]] = mapped_column(Text)

    category: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    subcategory: Mapped[Optional[str]] = mapped_column(String(128))
    confidence: Mapped[Optional[float]] = mapped_column(Float)
    sentiment: Mapped[Optional[str]] = mapped_column(String(32))
    urgency_signals: Mapped[list[str]] = mapped_column(JSON, default=list)
    summary: Mapped[Optional[str]] = mapped_column(Text)
    language: Mapped[Optional[str]] = mapped_column(String(16))
    entities: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    customer_tier: Mapped[Optional[str]] = mapped_column(String(32))

    priority: Mapped[Optional[str]] = mapped_column(String(4), index=True)  # P1..P4
    score: Mapped[Optional[int]] = mapped_column(Integer)
    score_breakdown: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)

    team: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    assignee_id: Mapped[Optional[int]] = mapped_column(ForeignKey("agents.id"))
    routing_rule: Mapped[Optional[str]] = mapped_column(String(128))

    # SLA clock: sla_due_at is when the reply to the customer's latest message is due.
    # first_response_at is set when we reply, and cleared again when the customer writes back.
    sla_due_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), index=True)
    first_response_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    escalation_level: Mapped[int] = mapped_column(Integer, default=0)
    escalated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    assignee: Mapped[Optional[Agent]] = relationship()
    messages: Mapped[list["Message"]] = relationship(
        back_populates="ticket", order_by="Message.received_at", cascade="all, delete-orphan"
    )
    drafts: Mapped[list["Draft"]] = relationship(
        back_populates="ticket", order_by="Draft.created_at", cascade="all, delete-orphan"
    )
    events: Mapped[list["Event"]] = relationship(
        back_populates="ticket", order_by="Event.created_at", cascade="all, delete-orphan"
    )


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_message_source_external"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    direction: Mapped[str] = mapped_column(String(8), default="in")  # in | out
    source: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(998))  # RFC Message-ID or generated id
    in_reply_to: Mapped[Optional[str]] = mapped_column(String(998))
    references: Mapped[Optional[str]] = mapped_column(Text)
    from_email: Mapped[str] = mapped_column(String(255))
    from_name: Mapped[Optional[str]] = mapped_column(String(255))
    to_email: Mapped[Optional[str]] = mapped_column(String(998))
    subject: Mapped[str] = mapped_column(String(998), default="")
    body_text: Mapped[str] = mapped_column(Text, default="")   # full plain-text body (as received)
    body_clean: Mapped[str] = mapped_column(Text, default="")  # new content only (quotes/signature stripped)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    headers: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))  # pipeline finished
    sent_by_id: Mapped[Optional[int]] = mapped_column(ForeignKey("agents.id"))  # outbound only

    ticket: Mapped[Ticket] = relationship(back_populates="messages")


class Classification(Base):
    __tablename__ = "classifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    prompt_version: Mapped[str] = mapped_column(String(32))
    raw_output: Mapped[Optional[str]] = mapped_column(Text)
    parsed: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    valid: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[Optional[str]] = mapped_column(Text)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DraftStatus:
    PENDING = "pending"
    SENDING = "sending"
    REJECTED = "rejected"
    SENT = "sent"
    SEND_FAILED = "send_failed"
    SUPERSEDED = "superseded"


class Draft(Base):
    __tablename__ = "drafts"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    sources: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default=DraftStatus.PENDING)
    final_text: Mapped[Optional[str]] = mapped_column(Text)
    edited: Mapped[Optional[bool]] = mapped_column(Boolean)
    reviewer_id: Mapped[Optional[int]] = mapped_column(ForeignKey("agents.id"))
    reject_reason: Mapped[Optional[str]] = mapped_column(Text)
    send_error: Mapped[Optional[str]] = mapped_column(Text)
    prompt_version: Mapped[Optional[str]] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))

    ticket: Mapped[Ticket] = relationship(back_populates="drafts")
    reviewer: Mapped[Optional[Agent]] = relationship()


class Event(Base):
    """Audit log: every automated decision and every human action."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[Optional[int]] = mapped_column(ForeignKey("tickets.id"), index=True)
    actor: Mapped[str] = mapped_column(String(255), default="system")
    type: Mapped[str] = mapped_column(String(64), index=True)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    ticket: Mapped[Optional[Ticket]] = relationship(back_populates="events")


class MailboxState(Base):
    __tablename__ = "mailbox_state"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    uidvalidity: Mapped[Optional[int]] = mapped_column(Integer)
    last_uid: Mapped[int] = mapped_column(Integer, default=0)
    last_polled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[Optional[str]] = mapped_column(Text)


class FormSubmission(Base):
    """Used for per-IP rate limiting of the public contact form."""

    __tablename__ = "form_submissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    ip: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


def log_event(session, ticket_id: Optional[int], type_: str, data: Optional[dict] = None, actor: str = "system") -> None:
    session.add(Event(ticket_id=ticket_id, type=type_, data=data or {}, actor=actor))
