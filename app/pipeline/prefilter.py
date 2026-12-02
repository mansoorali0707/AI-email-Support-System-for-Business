"""Cheap checks before any LLM call: auto-replies, bounces, header spam flags, PII redaction."""

import re
from typing import Optional

from app.models import Message

BOUNCE_SENDERS = re.compile(r"^(mailer-daemon|postmaster|bounce[s]?|no-?reply-bounce)[@+]", re.I)


def auto_reply_reason(msg: Message) -> Optional[str]:
    """Return why this message should not be treated as a customer request, or None."""
    h = {k.lower(): (v or "").lower() for k, v in (msg.headers or {}).items()}
    if BOUNCE_SENDERS.match(msg.from_email or ""):
        return "bounce"
    if h.get("auto-submitted", "no") not in ("", "no"):
        return "auto_reply"
    if "x-autoreply" in h or "x-autorespond" in h:
        return "auto_reply"
    if h.get("precedence") in ("bulk", "junk", "auto_reply", "list"):
        return "bulk"
    if h.get("x-spam-flag") == "yes":
        return "spam_header"
    auth = h.get("authentication-results", "")
    if "dmarc=fail" in auth and "spf=fail" in auth:
        return "auth_fail"
    subj = (msg.subject or "").lower()
    if subj.startswith(("automatic reply:", "out of office", "auto:", "autoreply", "undeliverable:", "delivery status notification")):
        return "auto_reply"
    return None


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for d in reversed(digits):
        n = int(d)
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        total += n
        alt = not alt
    return total % 10 == 0


_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){3,7}(?:[ ]?[A-Z0-9]{1,3})?\b")


def redact(text: str) -> str:
    """Mask card numbers (Luhn-checked), US SSNs and IBANs before text leaves our system."""

    def card(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return "[REDACTED_CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)

    text = _CARD.sub(card, text)
    text = _SSN.sub("[REDACTED_SSN]", text)
    return _IBAN.sub("[REDACTED_IBAN]", text)
