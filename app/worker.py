"""Celery app (TASK_MODE=celery).

  celery -A app.worker worker --loglevel=info
  celery -A app.worker beat   --loglevel=info
"""

import logging

from celery import Celery

from app.config import get_settings

settings = get_settings()
log = logging.getLogger(__name__)

celery_app = Celery("triage", broker=settings.redis_url, backend=None)
celery_app.conf.update(
    task_acks_late=True,              # re-deliver if a worker dies mid-task (pipeline is idempotent)
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="triage",
    timezone="UTC",
    beat_schedule={
        "poll-mailboxes": {"task": "triage.poll_mailboxes", "schedule": float(settings.imap_poll_interval_seconds)},
        "check-slas": {"task": "triage.check_slas", "schedule": float(settings.sla_check_interval_seconds)},
    },
)


@celery_app.task(name="triage.process_message", bind=True, max_retries=3, default_retry_delay=30)
def process_message_task(self, ticket_id: int, message_id: int) -> None:
    from app.pipeline.runner import process_message

    try:
        process_message(ticket_id, message_id)
    except Exception as exc:
        raise self.retry(exc=exc)


@celery_app.task(name="triage.send_draft")
def send_draft_task(draft_id: int) -> None:
    # No automatic retry: a resend could duplicate an email. Failures surface in the UI.
    from app.replies import send_draft

    send_draft(draft_id)


@celery_app.task(name="triage.regenerate_draft")
def regenerate_draft_task(ticket_id: int) -> None:
    from app.pipeline.runner import regenerate_draft

    regenerate_draft(ticket_id)


@celery_app.task(name="triage.poll_mailboxes", expires=float(settings.imap_poll_interval_seconds))
def poll_mailboxes_task() -> dict:
    from app.mail.imap_poller import poll_all

    return poll_all()


@celery_app.task(name="triage.check_slas")
def check_slas_task() -> int:
    from app.pipeline.escalate import check_slas

    return check_slas()
