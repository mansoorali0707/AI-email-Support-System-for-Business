"""Public HTTP endpoints: inbound email webhook, contact form, health check."""

import base64
import binascii
import logging
import re
from datetime import timedelta
from email.utils import parseaddr
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.ingest import ingest_message
from app.mail.parse import KEPT_HEADERS, NormalizedMessage, extract_ticket_ref, html_to_text, new_external_id, parse_raw_email
from app.models import FormSubmission, utcnow
from app.security import verify_signature

log = logging.getLogger(__name__)
router = APIRouter()

EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
MAX_BODY_BYTES = 10 * 1024 * 1024


@router.get("/healthz")
def healthz(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"ok": True}


class InboundEmail(BaseModel):
    raw: Optional[str] = None  # base64-encoded RFC 822 message (preferred)
    mailbox: Optional[str] = None
    from_: Optional[str] = Field(default=None, alias="from")
    to: Optional[str] = None
    subject: Optional[str] = ""
    text: Optional[str] = None
    html: Optional[str] = None
    message_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    references: Optional[str] = None
    headers: dict[str, str] = Field(default_factory=dict)


@router.post("/api/inbound/email")
async def inbound_email(request: Request):
    """Generic inbound-email webhook for forwarders (Postmark, Mailgun, SendGrid, Cloudflare Email
    Workers, a custom relay...). Map your provider's payload to this shape in a small adapter, or
    forward the raw MIME as base64 in `raw`. Requires an HMAC-SHA256 signature in X-Signature."""
    settings = get_settings()
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(413, "payload too large")
    if settings.inbound_webhook_secret:
        if not verify_signature(settings.inbound_webhook_secret, body, request.headers.get("x-signature")):
            raise HTTPException(401, "invalid signature")
    elif settings.is_prod:
        raise HTTPException(503, "webhook secret not configured")

    try:
        payload = InboundEmail.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False))

    if payload.raw:
        try:
            raw = base64.b64decode(payload.raw, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "raw must be base64")
        nm = parse_raw_email(raw, source="webhook", mailbox=payload.mailbox)
    else:
        name, addr = parseaddr(payload.from_ or "")
        if not EMAIL_RE.match(addr or ""):
            raise HTTPException(422, "a valid 'from' address is required")
        body_text = payload.text or (html_to_text(payload.html) if payload.html else "")
        headers = {k.lower(): v for k, v in payload.headers.items() if k.lower() in KEPT_HEADERS}
        nm = NormalizedMessage(
            source="webhook",
            external_id=(payload.message_id or new_external_id("webhook"))[:998],
            from_email=addr.lower(),
            from_name=name or None,
            to_email=(payload.to or "")[:998],
            subject=(payload.subject or "")[:998],
            body_text=body_text[:50_000],
            in_reply_to=payload.in_reply_to,
            references=payload.references,
            headers=headers,
            mailbox=payload.mailbox,
            ticket_ref=extract_ticket_ref(payload.subject or ""),
        )

    res = ingest_message(nm)
    return {"status": res.status, "ticket_id": res.ticket_id}


class ContactForm(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(max_length=254)
    subject: str = Field(default="", max_length=300)
    message: str = Field(min_length=5, max_length=20_000)
    website: str = ""  # honeypot: real users never fill this hidden field


@router.post("/api/contact")
async def contact(request: Request, db: Session = Depends(get_db)):
    settings = get_settings()
    origin = (request.headers.get("origin") or "").rstrip("/")
    if settings.allowed_origins and origin and origin not in settings.allowed_origins:
        raise HTTPException(403, "origin not allowed")

    is_json = request.headers.get("content-type", "").startswith("application/json")
    try:
        data = await request.json() if is_json else dict(await request.form())
        form = ContactForm(**{k: str(v) for k, v in data.items() if k in ContactForm.model_fields})
    except (ValidationError, ValueError) as exc:
        msg = exc.errors(include_url=False, include_context=False) if isinstance(exc, ValidationError) else "invalid body"
        return JSONResponse({"ok": False, "error": msg}, status_code=422)

    if not EMAIL_RE.match(form.email.strip()):
        return JSONResponse({"ok": False, "error": "invalid email"}, status_code=422)

    if form.website:
        log.info("contact form honeypot triggered")
        return _contact_ok(is_json, None)  # pretend success so bots don't adapt

    ip = request.client.host if request.client else "unknown"
    recent = db.scalar(
        select(func.count(FormSubmission.id)).where(
            FormSubmission.ip == ip, FormSubmission.created_at >= utcnow() - timedelta(hours=1)
        )
    )
    if (recent or 0) >= settings.contact_form_rate_limit_per_hour:
        return JSONResponse({"ok": False, "error": "too many requests"}, status_code=429)
    db.add(FormSubmission(ip=ip))
    db.commit()

    nm = NormalizedMessage(
        source="form",
        external_id=new_external_id("form"),
        from_email=form.email.strip().lower(),
        from_name=form.name.strip(),
        to_email="contact-form",
        subject=form.subject.strip() or "Contact form message",
        body_text=form.message.strip(),
    )
    res = ingest_message(nm)
    return _contact_ok(is_json, res.ticket_id)


def _contact_ok(is_json: bool, ticket_id: Optional[int]):
    if is_json:
        return {"ok": True, "reference": f"#{ticket_id}" if ticket_id else None}
    ref = f" Your reference is #{ticket_id}." if ticket_id else ""
    return HTMLResponse(f"<!doctype html><title>Thanks</title><p>Thanks, we received your message.{ref}</p>")
