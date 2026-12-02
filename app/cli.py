"""Admin commands.

  python -m app.cli init-db
  python -m app.cli create-agent --email a@x.com --name "Ann" --team billing [--role admin]
  python -m app.cli seed-demo
  python -m app.cli poll-once
  python -m app.cli check-sla
  python -m app.cli reprocess-pending
"""

import argparse
import getpass
import os
import sys

from sqlalchemy import select


def _init():
    from app.db import init_db

    init_db()


def cmd_init_db(_):
    _init()
    print("Database tables created.")


def cmd_create_agent(args):
    from app.db import session_scope
    from app.models import Agent
    from app.security import hash_password

    _init()
    password = os.environ.get(args.password_env) if args.password_env else None
    if not password:
        password = getpass.getpass("Password (min 12 chars): ")
    if len(password) < 12:
        sys.exit("Password must be at least 12 characters.")
    with session_scope() as s:
        email = args.email.strip().lower()
        agent = s.scalars(select(Agent).where(Agent.email == email)).first()
        if agent:
            agent.name, agent.team, agent.role = args.name, args.team, args.role
            agent.password_hash = hash_password(password)
            agent.active = True
            print(f"Updated agent {email}.")
        else:
            s.add(Agent(email=email, name=args.name, team=args.team, role=args.role, password_hash=hash_password(password)))
            print(f"Created agent {email} in team {args.team}.")


DEMO_AGENTS = [
    ("admin@example.com", "Admin", "support", "admin"),
    ("sam@example.com", "Sam Support", "support", "agent"),
    ("bill@example.com", "Bill Billing", "billing", "agent"),
    ("tess@example.com", "Tess Tech", "tech", "agent"),
    ("sally@example.com", "Sally Sales", "sales", "agent"),
    ("cora@example.com", "Cora CX", "cx", "agent"),
    ("otto@example.com", "Otto Oncall", "oncall", "agent"),
    ("sec@example.com", "Sec Team", "security", "agent"),
]

DEMO_CUSTOMERS = [
    ("cfo@bigcorp.com", "Dana Whitfield", "BigCorp", "enterprise", 120000, "sally@example.com"),
    ("ops@midsize.io", "Lee Park", "Midsize", "pro", 9000, None),
    ("prospect@newco.com", "Ari Gold", "NewCo", "free", 0, "sally@example.com"),
]

DEMO_MESSAGES = [
    ("Dana Whitfield", "cfo@bigcorp.com", "Charged twice this month",
     "Hi, we were charged twice for invoice INV-20931 ($4,800). This is unacceptable. Please refund the duplicate "
     "charge by Friday or we will have to escalate this with our lawyers."),
    ("Lee Park", "ops@midsize.io", "API returning 500 errors - production down",
     "Since 9am every call to the sync API fails with error: 500 Internal Server Error. Our production is down "
     "for all users. Please help ASAP!!"),
    ("Jo Bloggs", "jo@gmail.com", "Can't log in",
     "I forgot my password and the reset link never arrives. Can you help me get back into my account?"),
    ("Ari Gold", "prospect@newco.com", "Pricing for 50 seats",
     "Hello, we're evaluating your product for our team of 50. Could you send a quote for the enterprise plan "
     "and maybe set up a demo next week?"),
    ("Growth Hacker", "seo@rank-fast.biz", "Rank #1 on Google",
     "We offer guaranteed backlinks and SEO services to rank #1 on Google. Reply for our price list. Unsubscribe here."),
    ("Pat Smith", "pat@example.org", "Very disappointed",
     "Your support agent was rude to me on the phone yesterday and nobody followed up. Terrible experience, I'm "
     "thinking of switching to a competitor."),
    ("Kim Lee", "kim@example.net", "Feature request: dark mode",
     "Love the app! It would be great if you could add a dark mode. Thanks!"),
    ("Max Mustermann", "max@example.de", "Account hacked?",
     "I got an email that my password was changed but it wasn't me. I think my account is compromised. "
     "Please lock it now."),
]


def cmd_seed_demo(args):
    from app import tasks
    from app.db import session_scope
    from app.ingest import ingest_message
    from app.mail.parse import NormalizedMessage, new_external_id
    from app.models import Agent, Customer
    from app.security import hash_password

    from app.config import get_settings

    if get_settings().is_prod:
        sys.exit("seed-demo is disabled when APP_ENV=prod.")
    _init()
    password = args.password or os.environ.get("DEMO_PASSWORD") or "demo-password-123"
    with session_scope() as s:
        for email, name, team, role in DEMO_AGENTS:
            if not s.scalars(select(Agent).where(Agent.email == email)).first():
                s.add(Agent(email=email, name=name, team=team, role=role, password_hash=hash_password(password)))
        for email, name, company, tier, arr, owner in DEMO_CUSTOMERS:
            if not s.scalars(select(Customer).where(Customer.email == email)).first():
                s.add(Customer(email=email, name=name, company=company, tier=tier, arr=arr, account_owner_email=owner))
    print(f"Demo agents ready (password: {password}). Log in as admin@example.com.")

    if args.no_messages:
        return
    for name, email, subject, body in DEMO_MESSAGES:
        res = ingest_message(NormalizedMessage(
            source="form", external_id=new_external_id("demo"), from_email=email, from_name=name,
            to_email="contact-form", subject=subject, body_text=body,
        ))
        print(f"  {res.status:<9} ticket #{res.ticket_id}: {subject}")
    if tasks._pool is not None:
        print("Running AI pipeline on demo tickets...")
        tasks._pool.shutdown(wait=True)
    print("Done.")


def cmd_poll_once(_):
    from app.mail.imap_poller import poll_all

    _init()
    print(poll_all() or "No IMAP mailboxes configured (config/mailboxes.yaml).")
    _drain()


def cmd_check_sla(_):
    from app.pipeline.escalate import check_slas

    _init()
    print(f"{check_slas()} tickets bumped.")


def cmd_reprocess_pending(_):
    """Re-queue inbound messages the pipeline never finished (e.g. after a crash)."""
    from app.db import session_scope
    from app.models import Message
    from app.tasks import enqueue_pipeline

    _init()
    with session_scope() as s:
        rows = s.execute(select(Message.ticket_id, Message.id).where(Message.direction == "in", Message.processed_at.is_(None))).all()
    for ticket_id, message_id in rows:
        enqueue_pipeline(ticket_id, message_id)
    print(f"Queued {len(rows)} messages.")
    _drain()


def _drain():
    from app import tasks

    if tasks._pool is not None:
        tasks._pool.shutdown(wait=True)


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db").set_defaults(fn=cmd_init_db)

    ca = sub.add_parser("create-agent")
    ca.add_argument("--email", required=True)
    ca.add_argument("--name", required=True)
    ca.add_argument("--team", required=True)
    ca.add_argument("--role", default="agent", choices=["agent", "admin"])
    ca.add_argument("--password-env", help="read the password from this env var instead of prompting")
    ca.set_defaults(fn=cmd_create_agent)

    sd = sub.add_parser("seed-demo")
    sd.add_argument("--password", help="password for all demo agents (default demo-password-123)")
    sd.add_argument("--no-messages", action="store_true")
    sd.set_defaults(fn=cmd_seed_demo)

    sub.add_parser("poll-once").set_defaults(fn=cmd_poll_once)
    sub.add_parser("check-sla").set_defaults(fn=cmd_check_sla)
    sub.add_parser("reprocess-pending").set_defaults(fn=cmd_reprocess_pending)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
