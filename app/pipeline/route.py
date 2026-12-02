"""Step 5: first-match routing rules (config/routing_rules.yaml) + agent assignment."""

from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Agent, Customer, Ticket, TicketStatus
from app.yaml_config import RoutingRule, routing_rules


@dataclass
class RouteDecision:
    rule: str
    team: Optional[str]
    assignee_id: Optional[int]
    status: Optional[str] = None
    notify: list[str] = field(default_factory=list)


def _as_list(v: Any) -> list:
    return v if isinstance(v, list) else [v]


def _matches(rule: RoutingRule, t: Ticket, customer: Optional[Customer]) -> bool:
    w = rule.when
    if "category" in w and t.category not in _as_list(w["category"]):
        return False
    if "priority" in w and t.priority not in _as_list(w["priority"]):
        return False
    if "min_confidence" in w and (t.confidence or 0) < float(w["min_confidence"]):
        return False
    if "any_signal" in w and not set(t.urgency_signals or []) & set(_as_list(w["any_signal"])):
        return False
    if "customer_tier" in w and (t.customer_tier or "free") not in _as_list(w["customer_tier"]):
        return False
    if "product" in w:
        product = ((t.entities or {}).get("product") or "").lower()
        if product not in [p.lower() for p in _as_list(w["product"])]:
            return False
    if "has_account_owner" in w:
        has_owner = bool(customer and customer.account_owner_email)
        if has_owner != bool(w["has_account_owner"]):
            return False
    return True


def _available(s: Session, team: str):
    return select(Agent).where(Agent.team == team, Agent.active.is_(True), Agent.on_shift.is_(True))


def least_loaded(s: Session, team: str) -> Optional[int]:
    load = (
        select(Ticket.assignee_id, func.count(Ticket.id).label("n"))
        .where(Ticket.status.in_(TicketStatus.ACTIVE))
        .group_by(Ticket.assignee_id)
        .subquery()
    )
    row = s.execute(
        _available(s, team)
        .outerjoin(load, load.c.assignee_id == Agent.id)
        .order_by(func.coalesce(load.c.n, 0), Agent.id)
        .limit(1)
    ).scalars().first()
    return row.id if row else None


def round_robin(s: Session, team: str) -> Optional[int]:
    last = (
        select(Ticket.assignee_id, func.max(Ticket.id).label("last_id"))
        .where(Ticket.team == team)
        .group_by(Ticket.assignee_id)
        .subquery()
    )
    row = s.execute(
        _available(s, team)
        .outerjoin(last, last.c.assignee_id == Agent.id)
        .order_by(func.coalesce(last.c.last_id, 0), Agent.id)
        .limit(1)
    ).scalars().first()
    return row.id if row else None


def route(s: Session, t: Ticket, customer: Optional[Customer]) -> RouteDecision:
    for rule in routing_rules():
        if not _matches(rule, t, customer):
            continue
        team = rule.then.get("team")
        team = None if team in (None, "none") else team
        mode = rule.then.get("assign", "none")
        assignee: Optional[int] = None
        if team and mode == "least_loaded":
            assignee = least_loaded(s, team)
        elif team and mode == "round_robin":
            assignee = round_robin(s, team)
        elif team and mode == "account_owner":
            owner = None
            if customer and customer.account_owner_email:
                owner = s.scalars(
                    select(Agent).where(Agent.email == customer.account_owner_email.lower(), Agent.active.is_(True))
                ).first()
            assignee = owner.id if owner else round_robin(s, team)
        return RouteDecision(rule.name, team, assignee, rule.then.get("status"), list(rule.then.get("notify", [])))
    return RouteDecision("no_match", "support", None)
