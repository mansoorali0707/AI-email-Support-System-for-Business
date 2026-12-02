"""Polls every configured IMAP mailbox for new mail. Works with any IMAP provider.

New mail is tracked by UID per mailbox (stored in mailbox_state). The folder is opened
read-only, so the poller never changes flags or moves messages.
"""

import imaplib
import logging
import re
import ssl
from datetime import datetime, timedelta, timezone

from app.config import get_settings
from app.db import session_scope
from app.mail.auth import get_access_token, get_password, xoauth2_string
from app.mail.parse import parse_raw_email
from app.models import MailboxState
from app.yaml_config import MailboxConfig, mailboxes

log = logging.getLogger(__name__)

MAX_PER_POLL = 200


def _connect(mb: MailboxConfig) -> imaplib.IMAP4:
    server = mb.imap
    assert server is not None
    ctx = ssl.create_default_context()
    if server.port == 993:
        conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(server.host, server.port, ssl_context=ctx, timeout=60)
    else:
        conn = imaplib.IMAP4(server.host, server.port, timeout=60)
        conn.starttls(ssl_context=ctx)
    if server.auth == "oauth2":
        assert server.oauth2 is not None, f"mailbox {mb.name}: oauth2 settings missing"
        auth_str = xoauth2_string(server.username, get_access_token(server.oauth2))
        conn.authenticate("XOAUTH2", lambda _: auth_str.encode())
    else:
        conn.login(server.username, get_password(server))
    return conn


def _uidvalidity(conn: imaplib.IMAP4) -> int | None:
    _, data = conn.response("UIDVALIDITY")
    if data and data[0]:
        try:
            return int(data[0])
        except (TypeError, ValueError):
            return None
    return None


def poll_mailbox(mb: MailboxConfig) -> int:
    """Fetch new messages from one mailbox. Returns how many were ingested."""
    from app.ingest import ingest_message  # local import avoids a cycle

    settings = get_settings()
    assert mb.imap is not None
    conn = _connect(mb)
    count = 0
    try:
        typ, _ = conn.select(f'"{mb.imap.folder}"', readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Cannot open folder {mb.imap.folder}")
        validity = _uidvalidity(conn)

        with session_scope() as s:
            state = s.get(MailboxState, mb.name) or MailboxState(name=mb.name, last_uid=0)
            s.add(state)
            if state.uidvalidity != validity:
                # First run, or the server renumbered the folder: start from a date window.
                state.uidvalidity = validity
                state.last_uid = 0
            last_uid = state.last_uid

        if last_uid == 0:
            since = (datetime.now(timezone.utc) - timedelta(days=settings.imap_initial_lookback_days)).strftime("%d-%b-%Y")
            typ, data = conn.uid("SEARCH", None, "SINCE", since)
        else:
            typ, data = conn.uid("SEARCH", None, "UID", f"{last_uid + 1}:*")
        if typ != "OK":
            raise RuntimeError("UID SEARCH failed")

        uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last_uid)[:MAX_PER_POLL]
        for uid in uids:
            typ, fetched = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
            raw = next((part[1] for part in fetched or [] if isinstance(part, tuple)), None)
            if typ == "OK" and raw:
                try:
                    ingest_message(parse_raw_email(raw, source="imap", mailbox=mb.name))
                    count += 1
                except Exception:
                    # One bad message must not block the mailbox; it's logged and skipped.
                    log.exception("mailbox %s: failed to ingest UID %s", mb.name, uid)
            with session_scope() as s:
                state = s.get(MailboxState, mb.name)
                state.last_uid = uid

        with session_scope() as s:
            state = s.get(MailboxState, mb.name)
            state.last_polled_at = datetime.now(timezone.utc)
            state.last_error = None
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return count


def poll_all() -> dict[str, int | str]:
    results: dict[str, int | str] = {}
    for mb in mailboxes():
        if not mb.imap:
            continue
        try:
            results[mb.name] = poll_mailbox(mb)
        except Exception as exc:
            log.exception("mailbox %s: poll failed", mb.name)
            # Keep only the exception type + first line; never store credentials.
            msg = re.sub(r"\s+", " ", f"{type(exc).__name__}: {exc}")[:500]
            with session_scope() as s:
                state = s.get(MailboxState, mb.name) or MailboxState(name=mb.name, last_uid=0)
                state.last_error = msg
                s.add(state)
            results[mb.name] = f"error: {msg}"
    return results
