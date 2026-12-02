"""Password hashing, session login, CSRF and webhook signature checks."""

import hashlib
import hmac
import secrets
from typing import Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Agent

_ITERATIONS = 600_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
    return hmac.compare_digest(dk.hex(), digest)


class LoginRequired(Exception):
    """Raised by current_agent; main.py turns it into a redirect to /login."""


def current_agent(request: Request, db: Session = Depends(get_db)) -> Agent:
    agent_id = request.session.get("agent_id")
    agent: Optional[Agent] = db.get(Agent, agent_id) if agent_id else None
    if not agent or not agent.active:
        request.session.clear()
        raise LoginRequired()
    return agent


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        request.session["csrf"] = tok
    return tok


async def verify_csrf(request: Request) -> None:
    form = await request.form()
    sent = form.get("csrf_token") or ""
    expected = request.session.get("csrf") or ""
    if not expected or not hmac.compare_digest(str(sent), expected):
        raise HTTPException(status_code=403, detail="Invalid CSRF token. Reload the page and try again.")


def verify_signature(secret: str, body: bytes, signature: Optional[str]) -> bool:
    """Signature = hex HMAC-SHA256 of the raw request body, optionally prefixed with 'sha256='."""
    if not signature:
        return False
    sig = signature.removeprefix("sha256=").strip()
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)
