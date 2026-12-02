"""Sends approved replies over SMTP, threaded into the customer's conversation."""

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from typing import Optional

from app.config import get_settings
from app.mail.auth import get_access_token, get_password, xoauth2_string
from app.yaml_config import MailboxConfig, ServerConfig

log = logging.getLogger(__name__)


@dataclass
class OutgoingEmail:
    to_email: str
    to_name: Optional[str]
    subject: str
    body: str
    in_reply_to: Optional[str]
    references: list[str]


def _default_server() -> Optional[ServerConfig]:
    s = get_settings()
    if not s.smtp_host:
        return None
    return ServerConfig(
        host=s.smtp_host,
        port=s.smtp_port,
        username=s.smtp_username,
        auth="password",
        password_env="SMTP_PASSWORD",
        starttls=s.smtp_starttls,
    )


def send_email(out: OutgoingEmail, mailbox: Optional[MailboxConfig]) -> str:
    """Send the email and return its Message-ID. Logs instead of sending when no SMTP is configured."""
    settings = get_settings()
    server = mailbox.smtp if mailbox and mailbox.smtp else _default_server()
    from_addr = mailbox.address if mailbox else settings.smtp_from
    from_name = mailbox.display_name if mailbox else None

    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_addr)) if from_name else from_addr
    msg["To"] = formataddr((out.to_name, out.to_email)) if out.to_name else out.to_email
    msg["Subject"] = out.subject
    msg_id = make_msgid(domain=from_addr.split("@")[-1])
    msg["Message-ID"] = msg_id
    if out.in_reply_to:
        msg["In-Reply-To"] = out.in_reply_to
    if out.references:
        msg["References"] = " ".join(out.references[-20:])
    msg["Auto-Submitted"] = "no"
    msg.set_content(out.body)

    if server is None:
        if settings.is_prod:
            raise RuntimeError("No SMTP server configured for this mailbox")
        log.warning("DRY RUN (no SMTP configured): would send to %s subject=%r", out.to_email, out.subject)
        return msg_id

    ctx = ssl.create_default_context()
    if server.port == 465:
        conn: smtplib.SMTP = smtplib.SMTP_SSL(server.host, server.port, context=ctx, timeout=30)
    else:
        conn = smtplib.SMTP(server.host, server.port, timeout=30)
    try:
        conn.ehlo()
        if server.port != 465 and server.starttls:
            conn.starttls(context=ctx)
            conn.ehlo()
        if server.auth == "oauth2":
            assert server.oauth2 is not None, "oauth2 settings missing"
            auth_str = xoauth2_string(server.username, get_access_token(server.oauth2))
            conn.auth("XOAUTH2", lambda challenge=None: auth_str if challenge is None else "")
        elif server.username:
            conn.login(server.username, get_password(server))
        conn.send_message(msg)
    finally:
        try:
            conn.quit()
        except Exception:
            pass
    return msg_id
