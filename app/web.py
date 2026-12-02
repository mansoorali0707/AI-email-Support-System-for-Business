"""Review web app for agents: inbox, ticket detail, draft approval, overrides, metrics."""

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.config import ROOT_DIR
from app.db import get_db
from app.models import (
    Agent, Classification, Draft, DraftStatus, Event, MailboxState, Message, Ticket, TicketStatus, log_event, utcnow,
)
from app.pipeline.escalate import as_utc, sla_due
from app.pipeline.priority import LEVELS
from app.security import csrf_token, current_agent, verify_csrf, verify_password
from app.tasks import enqueue_pipeline, enqueue_regenerate, enqueue_send
from app.yaml_config import triage_config

router = APIRouter()
templates = Jinja2Templates(directory=str(ROOT_DIR / "app" / "templates"))


def _fmt_dt(value: Optional[datetime]) -> str:
    return as_utc(value).strftime("%Y-%m-%d %H:%M UTC") if value else "-"


def _due_in(value: Optional[datetime]) -> str:
    if not value:
        return "-"
    delta = as_utc(value) - utcnow()
    mins = int(delta.total_seconds() // 60)
    if mins < 0:
        return f"overdue {(-mins) // 60}h {(-mins) % 60}m"
    return f"{mins // 60}h {mins % 60}m"


templates.env.filters["dt"] = _fmt_dt
templates.env.filters["due_in"] = _due_in
templates.env.globals["is_overdue"] = lambda v: bool(v and as_utc(v) < utcnow())


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session.setdefault("flash", []).append({"kind": kind, "message": message})


def render(request: Request, name: str, ctx: dict, agent: Optional[Agent] = None, status_code: int = 200):
    ctx.update(
        request=request,
        agent=agent,
        csrf=csrf_token(request),
        flashes=request.session.pop("flash", []),
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# --- auth ---------------------------------------------------------------------------------

@router.get("/login")
def login_page(request: Request):
    return render(request, "login.html", {})


@router.post("/login", dependencies=[Depends(verify_csrf)])
def login(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    agent = db.scalars(select(Agent).where(Agent.email == email.strip().lower())).first()
    if not agent or not agent.active or not verify_password(password, agent.password_hash):
        flash(request, "Wrong email or password.", "error")
        return _redirect("/login")
    request.session.clear()  # new session id contents on login
    request.session["agent_id"] = agent.id
    return _redirect("/")


@router.post("/logout", dependencies=[Depends(verify_csrf)])
def logout(request: Request):
    request.session.clear()
    return _redirect("/login")


@router.post("/me/shift", dependencies=[Depends(verify_csrf)])
def toggle_shift(request: Request, agent: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    agent.on_shift = not agent.on_shift
    db.commit()
    flash(request, "You are now " + ("on shift: new tickets can be assigned to you." if agent.on_shift else "off shift."))
    return _redirect(request.headers.get("referer") or "/")


# --- inbox --------------------------------------------------------------------------------

_priority_order = case({p: i for i, p in enumerate(LEVELS)}, value=Ticket.priority, else_=9)


@router.get("/")
def inbox(
    request: Request,
    status: str = "active",
    team: str = "",
    priority: str = "",
    category: str = "",
    mine: bool = False,
    q: str = "",
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
):
    stmt = select(Ticket)
    if status == "active":
        stmt = stmt.where(Ticket.status.in_(TicketStatus.ACTIVE))
    elif status in TicketStatus.ALL:
        stmt = stmt.where(Ticket.status == status)
    if team:
        stmt = stmt.where(Ticket.team == team)
    if priority:
        stmt = stmt.where(Ticket.priority == priority)
    if category:
        stmt = stmt.where(Ticket.category == category)
    if mine:
        stmt = stmt.where(Ticket.assignee_id == agent.id)
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Ticket.subject.ilike(like), Ticket.customer_email.ilike(like), Ticket.summary.ilike(like)))
    stmt = stmt.order_by(_priority_order, Ticket.sla_due_at.is_(None), Ticket.sla_due_at, Ticket.id.desc()).limit(200)
    tickets = db.scalars(stmt).all()

    counts = dict(db.execute(select(Ticket.status, func.count(Ticket.id)).group_by(Ticket.status)).all())
    teams = sorted({t for (t,) in db.execute(select(Agent.team).distinct()).all()} | {"support"})
    return render(request, "inbox.html", {
        "tickets": tickets,
        "counts": counts,
        "filters": {"status": status, "team": team, "priority": priority, "category": category, "mine": mine, "q": q},
        "statuses": TicketStatus.ALL,
        "teams": teams,
        "levels": LEVELS,
        "categories": list(triage_config().categories),
    }, agent)


# --- ticket detail ------------------------------------------------------------------------

def _get_ticket(db: Session, ticket_id: int) -> Ticket:
    t = db.get(Ticket, ticket_id)
    if not t:
        raise HTTPException(404, "ticket not found")
    return t


@router.get("/tickets/{ticket_id}")
def ticket_detail(request: Request, ticket_id: int, agent: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    t = _get_ticket(db, ticket_id)
    pending = next((d for d in reversed(t.drafts) if d.status in (DraftStatus.PENDING, DraftStatus.SEND_FAILED, DraftStatus.SENDING)), None)
    classifications = db.scalars(
        select(Classification).where(Classification.ticket_id == t.id).order_by(Classification.id.desc()).limit(5)
    ).all()
    agents = db.scalars(select(Agent).where(Agent.active.is_(True)).order_by(Agent.team, Agent.name)).all()
    teams = sorted({a.team for a in agents} | {"support"} | ({t.team} if t.team else set()))
    return render(request, "ticket.html", {
        "t": t,
        "draft": pending,
        "classifications": classifications,
        "agents": agents,
        "teams": teams,
        "levels": LEVELS,
        "categories": list(triage_config().categories),
        "statuses": TicketStatus.ALL,
    }, agent)


@router.post("/tickets/{ticket_id}/send", dependencies=[Depends(verify_csrf)])
def send_reply(
    request: Request,
    ticket_id: int,
    text: str = Form(...),
    draft_id: Optional[int] = Form(None),
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
):
    t = _get_ticket(db, ticket_id)
    text = text.strip()
    if not text:
        flash(request, "The reply is empty.", "error")
        return _redirect(f"/tickets/{t.id}")

    if draft_id:
        d = db.get(Draft, draft_id)
        if not d or d.ticket_id != t.id:
            raise HTTPException(404, "draft not found")
        if d.status not in (DraftStatus.PENDING, DraftStatus.SEND_FAILED):
            flash(request, f"This draft is already {d.status}.", "error")
            return _redirect(f"/tickets/{t.id}")
        d.final_text = text
        d.edited = " ".join(text.split()) != " ".join(d.text.split())
    else:
        d = Draft(ticket_id=t.id, text=text, final_text=text, edited=None, prompt_version="manual", sources=[])
        db.add(d)
    d.status = DraftStatus.SENDING
    d.reviewer_id = agent.id
    d.reviewed_at = utcnow()
    if not t.assignee_id:
        t.assignee_id = agent.id
    log_event(db, t.id, "reply_approved", {"edited": d.edited, "manual": draft_id is None}, actor=agent.email)
    db.commit()
    enqueue_send(d.id)
    flash(request, "Reply queued for sending.", "success")
    return _redirect(f"/tickets/{t.id}")


@router.post("/tickets/{ticket_id}/drafts/{draft_id}/reject", dependencies=[Depends(verify_csrf)])
def reject_draft(
    request: Request,
    ticket_id: int,
    draft_id: int,
    reason: str = Form(""),
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
):
    t = _get_ticket(db, ticket_id)
    d = db.get(Draft, draft_id)
    if not d or d.ticket_id != t.id or d.status != DraftStatus.PENDING:
        raise HTTPException(404, "pending draft not found")
    d.status = DraftStatus.REJECTED
    d.reject_reason = reason.strip()[:2000] or None
    d.reviewer_id = agent.id
    d.reviewed_at = utcnow()
    if t.status == TicketStatus.PENDING_REVIEW:
        t.status = TicketStatus.OPEN
    log_event(db, t.id, "draft_rejected", {"draft_id": d.id, "reason": d.reject_reason}, actor=agent.email)
    db.commit()
    flash(request, "Draft rejected. Write a reply below or regenerate.")
    return _redirect(f"/tickets/{t.id}")


@router.post("/tickets/{ticket_id}/regenerate", dependencies=[Depends(verify_csrf)])
def regenerate(request: Request, ticket_id: int, agent: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    t = _get_ticket(db, ticket_id)
    log_event(db, t.id, "draft_regenerate_requested", {}, actor=agent.email)
    db.commit()
    enqueue_regenerate(t.id)
    flash(request, "Generating a new draft. Refresh in a few seconds.")
    return _redirect(f"/tickets/{t.id}")


@router.post("/tickets/{ticket_id}/reprocess", dependencies=[Depends(verify_csrf)])
def reprocess(request: Request, ticket_id: int, agent: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    t = _get_ticket(db, ticket_id)
    last_in = next((m for m in reversed(t.messages) if m.direction == "in"), None)
    if not last_in:
        raise HTTPException(400, "no inbound message")
    last_in.processed_at = None
    t.pipeline_status = "pending"
    log_event(db, t.id, "reprocess_requested", {"message_id": last_in.id}, actor=agent.email)
    db.commit()
    enqueue_pipeline(t.id, last_in.id)
    flash(request, "Re-running the AI pipeline. Refresh in a few seconds.")
    return _redirect(f"/tickets/{t.id}")


@router.post("/tickets/{ticket_id}/update", dependencies=[Depends(verify_csrf)])
def update_ticket(
    request: Request,
    ticket_id: int,
    category: str = Form(""),
    priority: str = Form(""),
    team: str = Form(""),
    assignee_id: str = Form(""),
    status: str = Form(""),
    agent: Agent = Depends(current_agent),
    db: Session = Depends(get_db),
):
    """Human overrides. Each change is logged as an 'override' event (the main quality signal)."""
    t = _get_ticket(db, ticket_id)
    new_assignee = int(assignee_id) if assignee_id.isdigit() else None
    if new_assignee is not None and not db.get(Agent, new_assignee):
        raise HTTPException(400, "unknown agent")

    changes = {}
    for field, value, allowed in (
        ("category", category, list(triage_config().categories)),
        ("priority", priority, LEVELS),
        ("status", status, TicketStatus.ALL),
        ("team", team, None),
    ):
        if value and value != getattr(t, field) and (allowed is None or value in allowed):
            changes[field] = (getattr(t, field), value)
            setattr(t, field, value)
    if assignee_id != "" and new_assignee != t.assignee_id:
        changes["assignee_id"] = (t.assignee_id, new_assignee)
        t.assignee_id = new_assignee

    if "priority" in changes and t.first_response_at is None:
        last_in = next((m for m in reversed(t.messages) if m.direction == "in"), None)
        t.sla_due_at = sla_due(t.priority, last_in.received_at if last_in else utcnow())
    if "category" in changes and t.status == TicketStatus.NEEDS_TRIAGE and "status" not in changes:
        changes["status"] = (t.status, TicketStatus.OPEN)
        t.status = TicketStatus.OPEN

    for field, (old, new) in changes.items():
        log_event(db, t.id, "override", {"field": field, "from": old, "to": new}, actor=agent.email)
    db.commit()
    flash(request, f"Updated {', '.join(changes)}." if changes else "Nothing changed.")
    return _redirect(f"/tickets/{t.id}")


# --- metrics ------------------------------------------------------------------------------

@router.get("/metrics")
def metrics(request: Request, days: int = 30, agent: Agent = Depends(current_agent), db: Session = Depends(get_db)):
    days = max(1, min(days, 365))
    since = utcnow() - timedelta(days=days)
    tickets = db.scalar(select(func.count(Ticket.id)).where(Ticket.created_at >= since)) or 0

    def count_by(col):
        return db.execute(
            select(col, func.count(Ticket.id)).where(Ticket.created_at >= since).group_by(col).order_by(func.count(Ticket.id).desc())
        ).all()

    def events(type_: str) -> list[Event]:
        return db.scalars(select(Event).where(Event.type == type_, Event.created_at >= since)).all()

    overrides = events("override")
    overridden = {f: len({e.ticket_id for e in overrides if e.data.get("field") == f}) for f in ("category", "priority", "team")}
    classified = len({e.ticket_id for e in events("classified")})

    ai_drafts = db.scalars(
        select(Draft).where(Draft.created_at >= since, or_(Draft.prompt_version.is_(None), Draft.prompt_version != "manual"))
    ).all()
    sent_unedited = sum(1 for d in ai_drafts if d.status == DraftStatus.SENT and d.edited is False)
    sent_edited = sum(1 for d in ai_drafts if d.status == DraftStatus.SENT and d.edited)
    rejected = sum(1 for d in ai_drafts if d.status == DraftStatus.REJECTED)
    reviewed = sent_unedited + sent_edited + rejected

    latency = db.scalar(select(func.avg(Classification.latency_ms)).where(Classification.created_at >= since, Classification.valid.is_(True)))
    invalid = db.scalar(select(func.count(Classification.id)).where(Classification.created_at >= since, Classification.valid.is_(False))) or 0

    first_replies = db.execute(
        select(Ticket.created_at, func.min(Message.received_at))
        .join(Message, Message.ticket_id == Ticket.id)
        .where(Message.direction == "out", Ticket.created_at >= since)
        .group_by(Ticket.id, Ticket.created_at)
    ).all()
    frt = [(as_utc(r) - as_utc(c)).total_seconds() / 60 for c, r in first_replies if c and r]

    def pct(n, d):
        return f"{100 * n / d:.0f}%" if d else "-"

    return render(request, "metrics.html", {
        "days": days,
        "tickets": tickets,
        "by_category": count_by(Ticket.category),
        "by_priority": count_by(Ticket.priority),
        "by_status": count_by(Ticket.status),
        "override_rates": {f: pct(n, classified) for f, n in overridden.items()},
        "classified": classified,
        "drafts": {"total": len(ai_drafts), "unedited": pct(sent_unedited, reviewed), "edited": pct(sent_edited, reviewed), "rejected": pct(rejected, reviewed), "reviewed": reviewed},
        "sla_breaches": len(events("sla_breach")),
        "escalations": len(events("escalated")),
        "avg_latency_ms": int(latency or 0),
        "invalid_outputs": invalid,
        "median_first_response_min": round(sorted(frt)[len(frt) // 2]) if frt else None,
        "mailboxes": db.scalars(select(MailboxState).order_by(MailboxState.name)).all(),
    }, agent)
