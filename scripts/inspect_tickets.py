"""Print a one-line summary per ticket (quick check after seeding or polling).

  python scripts/inspect_tickets.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.db import session_scope  # noqa: E402
from app.models import Ticket  # noqa: E402

with session_scope() as s:
    for t in s.scalars(select(Ticket).order_by(Ticket.id)):
        draft = t.drafts[-1].status if t.drafts else "-"
        print(
            f"#{t.id:<3} {t.priority or '-':<3} score={t.score!s:<4} {t.category or '-':<16} conf={t.confidence!s:<5} "
            f"{t.status:<15} team={t.team or '-':<9} assignee={(t.assignee.email if t.assignee else '-'):<20} "
            f"rule={t.routing_rule or '-':<16} signals={','.join(t.urgency_signals or []) or '-':<28} "
            f"draft={draft:<8} pipeline={t.pipeline_status} esc={t.escalation_level}"
        )
