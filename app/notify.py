"""Slack and PagerDuty notifications. Both log instead of sending when not configured."""

import logging

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)


def ticket_url(ticket_id: int) -> str:
    return f"{get_settings().base_url.rstrip('/')}/tickets/{ticket_id}"


def slack(text: str) -> bool:
    url = get_settings().slack_webhook_url
    if not url:
        log.info("[slack disabled] %s", text)
        return False
    try:
        r = httpx.post(url, json={"text": text}, timeout=10)
        r.raise_for_status()
        return True
    except httpx.HTTPError as exc:
        log.warning("slack notification failed: %s", type(exc).__name__)
        return False


def pagerduty(ticket_id: int, summary: str, severity: str = "critical") -> bool:
    key = get_settings().pagerduty_routing_key
    if not key:
        log.info("[pagerduty disabled] ticket %s: %s", ticket_id, summary)
        return False
    body = {
        "routing_key": key,
        "event_action": "trigger",
        "dedup_key": f"ticket-{ticket_id}",
        "payload": {"summary": summary[:1000], "source": "support-triage", "severity": severity},
        "links": [{"href": ticket_url(ticket_id), "text": f"Ticket #{ticket_id}"}],
    }
    try:
        r = httpx.post("https://events.pagerduty.com/v2/enqueue", json=body, timeout=10)
        r.raise_for_status()
        return True
    except httpx.HTTPError as exc:
        log.warning("pagerduty notification failed: %s", type(exc).__name__)
        return False
