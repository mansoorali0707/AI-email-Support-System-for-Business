"""Turns raw MIME / webhook payloads / form posts into one normalized message shape."""

import hashlib
import html
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Optional

from email_reply_parser import EmailReplyParser

# Headers kept for spam / auto-reply detection.
KEPT_HEADERS = [
    "auto-submitted",
    "x-autoreply",
    "x-autorespond",
    "precedence",
    "list-unsubscribe",
    "list-id",
    "authentication-results",
    "return-path",
    "x-spam-flag",
    "x-spam-status",
]

MAX_BODY_CHARS = 50_000


@dataclass
class NormalizedMessage:
    source: str  # imap | webhook | form
    external_id: str
    from_email: str
    from_name: Optional[str]
    to_email: str
    subject: str
    body_text: str
    in_reply_to: Optional[str] = None
    references: Optional[str] = None
    headers: dict = field(default_factory=dict)
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    mailbox: Optional[str] = None
    ticket_ref: Optional[int] = None  # explicit ticket id, e.g. "[#123]" in the subject

    @property
    def body_clean(self) -> str:
        return clean_body(self.body_text)

    @property
    def content_hash(self) -> str:
        h = hashlib.sha256()
        h.update(self.from_email.lower().encode())
        h.update(b"\0")
        h.update(normalize_subject(self.subject).encode())
        h.update(b"\0")
        h.update(self.body_clean.strip().encode())
        return h.hexdigest()


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    p = _TextExtractor()
    try:
        p.feed(markup)
        p.close()
    except Exception:
        return html.unescape(re.sub(r"<[^>]+>", " ", markup))
    text = "".join(p.parts)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()


_QUOTE_HEADER = re.compile(
    r"^(On .{5,200}wrote:|Am .{5,200}schrieb.*:|Le .{5,200}a écrit\s?:|-{2,}\s*Original Message\s*-{2,}|From:\s.+)$",
    re.IGNORECASE | re.MULTILINE,
)


def clean_body(text: str) -> str:
    """Return only the newest part of an email: strips quoted history and signatures."""
    if not text:
        return ""
    try:
        reply = EmailReplyParser.parse_reply(text)
    except Exception:
        reply = text
    reply = reply or text
    m = _QUOTE_HEADER.search(reply)
    if m and m.start() > 0:
        reply = reply[: m.start()]
    return reply.strip()[:MAX_BODY_CHARS]


_SUBJECT_PREFIX = re.compile(r"^\s*((re|fw|fwd|aw|wg|sv|antw)\s*(\[\d+\])?\s*:\s*)+", re.IGNORECASE)
_TICKET_REF = re.compile(r"\[#(\d+)\]")


def normalize_subject(subject: str) -> str:
    s = _SUBJECT_PREFIX.sub("", subject or "")
    s = _TICKET_REF.sub("", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def extract_ticket_ref(subject: str) -> Optional[int]:
    m = _TICKET_REF.search(subject or "")
    return int(m.group(1)) if m else None


def _best_body(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    if part.get_content_type() == "text/html":
        content = html_to_text(content)
    return content[:MAX_BODY_CHARS]


def parse_raw_email(raw: bytes, source: str, mailbox: Optional[str] = None) -> NormalizedMessage:
    msg: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)  # type: ignore[assignment]

    from_name, from_email = parseaddr(str(msg.get("From", "")))
    to_addrs = [a for _, a in getaddresses([str(v) for v in msg.get_all("To", []) + msg.get_all("Cc", [])]) if a]
    subject = str(msg.get("Subject", "") or "")

    message_id = (str(msg.get("Message-ID", "")) or "").strip()
    if not message_id:
        message_id = "<gen-" + hashlib.sha256(raw).hexdigest()[:32] + "@triage.local>"

    received_at = datetime.now(timezone.utc)
    if msg.get("Date"):
        try:
            dt = parsedate_to_datetime(str(msg["Date"]))
            received_at = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pass

    headers = {h: str(msg[h]) for h in KEPT_HEADERS if msg.get(h) is not None}

    return NormalizedMessage(
        source=source,
        external_id=message_id[:998],
        from_email=from_email.lower(),
        from_name=from_name or None,
        to_email=", ".join(to_addrs)[:998],
        subject=subject[:998],
        body_text=_best_body(msg),
        in_reply_to=(str(msg.get("In-Reply-To", "")) or None),
        references=(str(msg.get("References", "")) or None),
        headers=headers,
        received_at=received_at,
        mailbox=mailbox,
        ticket_ref=extract_ticket_ref(subject),
    )


def new_external_id(prefix: str) -> str:
    return f"<{prefix}-{uuid.uuid4().hex}@triage.local>"


def message_ids_in(*values: Optional[str]) -> list[str]:
    """Split In-Reply-To / References headers into individual <message-ids>."""
    ids: list[str] = []
    for v in values:
        if v:
            ids.extend(re.findall(r"<[^<>\s]+>", v))
    return ids
