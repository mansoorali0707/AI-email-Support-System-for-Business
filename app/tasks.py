"""Dispatch background work either to in-process threads (TASK_MODE=inline) or Celery."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app.config import get_settings

log = logging.getLogger(__name__)

_pool: ThreadPoolExecutor | None = None


def _executor() -> ThreadPoolExecutor:
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="triage")
    return _pool


def _run_inline(fn, *args) -> None:
    def wrapper():
        try:
            fn(*args)
        except Exception:
            log.exception("background task %s failed", fn.__name__)

    _executor().submit(wrapper)


def enqueue_pipeline(ticket_id: int, message_id: int) -> None:
    if get_settings().task_mode == "celery":
        from app.worker import process_message_task

        process_message_task.delay(ticket_id, message_id)
    else:
        from app.pipeline.runner import process_message

        _run_inline(process_message, ticket_id, message_id)


def enqueue_send(draft_id: int) -> None:
    if get_settings().task_mode == "celery":
        from app.worker import send_draft_task

        send_draft_task.delay(draft_id)
    else:
        from app.replies import send_draft

        _run_inline(send_draft, draft_id)


def enqueue_regenerate(ticket_id: int) -> None:
    if get_settings().task_mode == "celery":
        from app.worker import regenerate_draft_task

        regenerate_draft_task.delay(ticket_id)
    else:
        from app.pipeline.runner import regenerate_draft

        _run_inline(regenerate_draft, ticket_id)


def start_inline_scheduler(stop: threading.Event) -> threading.Thread:
    """In inline mode, run the mailbox poller and SLA check on timers inside the web process."""
    from app.mail.imap_poller import poll_all
    from app.pipeline.escalate import check_slas

    settings = get_settings()

    def loop():
        next_poll = next_sla = 0.0
        while not stop.is_set():
            now = time.monotonic()
            if now >= next_poll:
                try:
                    poll_all()
                except Exception:
                    log.exception("mailbox poll failed")
                next_poll = now + settings.imap_poll_interval_seconds
            if now >= next_sla:
                try:
                    check_slas()
                except Exception:
                    log.exception("SLA check failed")
                next_sla = now + settings.sla_check_interval_seconds
            stop.wait(5)

    th = threading.Thread(target=loop, name="triage-scheduler", daemon=True)
    th.start()
    return th
