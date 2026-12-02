"""End-to-end smoke test against a running server (default http://localhost:8000).

Requires demo data (python -m app.cli seed-demo). Exercises: contact form, signed webhook,
threading of a follow-up, login, inbox, ticket page, sending a draft (dry run), override, metrics.

  python scripts/smoke_test.py [base_url]
"""

import hashlib
import hmac
import json
import os
import re
import sys
import time

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
SECRET = os.environ.get("INBOUND_WEBHOOK_SECRET", "")


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


def csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "no csrf token in page"
    return m.group(1)


def wait_done(c: httpx.Client, ticket_id: int):
    for _ in range(30):
        page = c.get(f"/tickets/{ticket_id}").text
        if "data-autorefresh" not in page:
            return page
        time.sleep(1)
    return page


with httpx.Client(base_url=BASE, timeout=30, follow_redirects=True) as c:
    check(c.get("/healthz").json() == {"ok": True}, "health check")

    r = c.post("/api/contact", json={"name": "Robin Test", "email": "robin@example.com",
                                     "subject": "Refund for invoice INV-7781",
                                     "message": "I was charged twice for invoice INV-7781, please refund the duplicate."})
    check(r.status_code == 200 and r.json()["ok"], f"contact form accepted {r.json()}")
    form_ticket = int(r.json()["reference"].lstrip("#"))

    r = c.post("/api/contact", json={"name": "Bot", "email": "bot@example.com", "message": "buy now cheap", "website": "x"})
    check(r.status_code == 200 and r.json()["reference"] is None, "honeypot silently dropped")

    r = c.post("/api/contact", json={"name": "", "email": "not-an-email", "message": "hi"})
    check(r.status_code == 422, "invalid contact form rejected")

    payload = {"from": "Casey <casey@example.com>", "to": "support@example.com", "subject": "App crashes on export",
               "text": "Export to CSV fails with error: Out of memory. Please fix.", "message_id": "<smoke-1@example.com>"}
    body = json.dumps(payload).encode()
    headers = {"content-type": "application/json"}
    if SECRET:
        headers["x-signature"] = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    r = c.post("/api/inbound/email", content=body, headers=headers)
    check(r.status_code == 200 and r.json()["status"] in ("created", "duplicate"), f"webhook email {r.json()}")
    webhook_ticket = r.json()["ticket_id"]

    r = c.post("/api/inbound/email", content=body, headers=headers)
    check(r.json()["status"] == "duplicate", "same Message-ID deduplicated")

    follow = {"from": "casey@example.com", "subject": "Re: App crashes on export",
              "text": "Any update? This is urgent, deadline is tomorrow.", "message_id": "<smoke-2@example.com>",
              "in_reply_to": "<smoke-1@example.com>"}
    fbody = json.dumps(follow).encode()
    if SECRET:
        headers["x-signature"] = "sha256=" + hmac.new(SECRET.encode(), fbody, hashlib.sha256).hexdigest()
    r = c.post("/api/inbound/email", content=fbody, headers=headers)
    check(r.json()["ticket_id"] == webhook_ticket and r.json()["status"] in ("appended", "duplicate"), "follow-up threaded into same ticket")

    check("/login" in str(c.get("/").url), "inbox requires login")
    page = c.get("/login").text
    r = c.post("/login", data={"email": "admin@example.com", "password": "demo-password-123", "csrf_token": csrf(page)})
    check("Inbox" in r.text and "Log out" in r.text, "login works")

    r = c.post("/tickets/1/update", data={"priority": "P4", "csrf_token": "wrong"})
    check(r.status_code == 403, "CSRF protection rejects bad token")

    inbox = c.get("/").text
    check("Charged twice this month" in inbox, "inbox lists tickets")

    page = wait_done(c, form_ticket)
    check("billing" in page and 'name="draft_id"' in page, f"form ticket #{form_ticket} classified with a draft")
    draft_text = re.search(r'<textarea name="text"[^>]*>(.*?)</textarea>', page, re.S).group(1)
    draft_id = re.search(r'name="draft_id" value="(\d+)"', page).group(1)
    r = c.post(f"/tickets/{form_ticket}/send",
               data={"csrf_token": csrf(page), "draft_id": draft_id, "text": draft_text.replace("&#39;", "'") + "\n\nPS: edited by agent"})
    check("Reply queued" in r.text, "draft approved and queued")
    page = wait_done(c, form_ticket)
    check("reply_sent" in page and "replied" in page, "reply sent (dry run) and ticket marked replied")

    page = wait_done(c, webhook_ticket)
    check("customer_followup" in page and page.count('class="msg in"') == 2, f"webhook ticket #{webhook_ticket} shows 2 inbound messages")
    r = c.post(f"/tickets/{webhook_ticket}/update", data={"csrf_token": csrf(page), "category": "technical_issue", "priority": "P2", "team": "tech", "assignee_id": "", "status": ""})
    check("Updated" in r.text or "Nothing changed" in r.text, "override saved")

    m = c.get("/metrics").text
    check("Human override rate" in m and "AI drafts" in m, "metrics page renders")
    print("\nAll smoke checks passed.")
