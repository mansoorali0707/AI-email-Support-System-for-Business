# Support Triage

AI triage for support email, inbound webhooks and a website contact form. Each message is
classified, prioritized, enriched, routed to a team and agent, given a draft reply, and
escalated when urgent. **Nothing is sent to a customer until an agent approves it** in the
review web app.

```
 IMAP (any provider) ─┐
 Inbound webhook ─────┼─▶ ingest ─▶ queue ─▶ prefilter ─▶ classify+extract (LLM) ─▶ priority score
 Contact form ────────┘   (dedupe,                (auto-reply,     (1 call, JSON schema)     (rules in YAML)
                           threading)              bounce, PII)                                  │
                                                                                                 ▼
 Review web app ◀── draft reply (LLM + KB) ◀── escalate (Slack/PagerDuty, SLA) ◀── route (rules + assignment)
   └─ approve/edit ─▶ SMTP reply, threaded with In-Reply-To + [#ticket] tag
```

## Quick start (local, no API key, no Docker)

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
.\.venv\Scripts\python -m app.cli seed-demo      # demo agents, customers, 8 sample tickets
.\.venv\Scripts\python -m uvicorn app.main:app --port 8000
```

Open http://localhost:8000 and log in as `admin@example.com` / `demo-password-123`.
The contact-form demo is at http://localhost:8000/static/contact-demo.html.

Defaults: SQLite, `TASK_MODE=inline` (background threads in the web process) and
`LLM_PROVIDER=fake` (keyword heuristics, so it works offline). With no SMTP configured,
replies are logged as a dry run.

To use a real model, set these in `.env`:

```ini
LLM_PROVIDER=openai          # any OpenAI-compatible API (OpenAI, Azure proxy, Groq, Ollama, vLLM...)
LLM_API_KEY=...
LLM_MODEL=<model id from your provider>
# LLM_BASE_URL=http://localhost:11434/v1   # e.g. Ollama

# or
LLM_PROVIDER=anthropic
LLM_API_KEY=...
LLM_MODEL=<model id>
```

## Production (Docker)

```powershell
copy .env.example .env    # set APP_ENV=prod, SECRET_KEY, INBOUND_WEBHOOK_SECRET, LLM_*, SMTP_*, SLACK_*
copy config\mailboxes.example.yaml config\mailboxes.yaml
docker compose up --build -d
docker compose exec web python -m app.cli create-agent --email you@company.com --name "You" --team support --role admin
```

The stack runs PostgreSQL, Redis, `web` (FastAPI), `worker` (Celery: pipeline, sending) and
`beat` (mailbox polling, SLA checks). Put it behind HTTPS (a reverse proxy or load balancer).
`APP_ENV=prod` refuses to start with a weak `SECRET_KEY`, without a webhook secret, or with
the fake LLM.

## Message sources

| Source | How | Notes |
|---|---|---|
| **Any email provider** | `config/mailboxes.yaml`, polled over IMAP every `IMAP_POLL_INTERVAL_SECONDS` | Gmail, Microsoft 365, Outlook.com, Yahoo, iCloud, Zoho, Fastmail, self-hosted. Password/app-password or OAuth2 (XOAUTH2). Microsoft 365 requires OAuth2 because basic auth is disabled. The folder is opened read-only; new mail is tracked by UID. |
| **Inbound webhook** | `POST /api/inbound/email` | For forwarders such as Postmark, Mailgun, SendGrid or Cloudflare Email Workers. Send `{"raw": "<base64 MIME>"}` or `{"from","to","subject","text","html","message_id","in_reply_to","references"}`. Sign the body with header `X-Signature: sha256=<hex HMAC-SHA256(body, INBOUND_WEBHOOK_SECRET)>`. |
| **Contact form (your web app)** | `POST /api/contact` (JSON or form-encoded): `name, email, subject, message` + honeypot `website` | Allowed origins in `CONTACT_FORM_ALLOWED_ORIGINS` (CORS), rate-limited per IP. Returns `{"ok": true, "reference": "#123"}`. |

Replies go out over the SMTP settings of the mailbox the ticket came in on. Contact-form and
webhook tickets use the default `SMTP_*` settings. Every reply subject carries `[#ticket-id]`
and `In-Reply-To`/`References` headers, so the customer's answer threads back into the same ticket.

## How each step works

| Step | Code | Behaviour |
|---|---|---|
| Ingest | `app/ingest.py`, `app/mail/` | Normalizes all sources. Dedupes by Message-ID and by content hash (24 h). Threads by `[#id]` in the subject (same sender only) or by `In-Reply-To`/`References`. Strips quoted history and signatures. Ignores mail from its own mailboxes to prevent loops. |
| Prefilter | `app/pipeline/prefilter.py` | Closes bounces and auto-replies (out-of-office replies on open tickets are ignored) before any LLM call. Masks card numbers (Luhn-checked), SSNs and IBANs before text is sent to the LLM (`REDACT_PII`). |
| Classify + extract | `app/pipeline/classify.py`, `app/llm/prompts.py` | One call with a strict JSON schema returns category, confidence, sentiment, urgency signals, summary, language and entities. Invalid output is retried once, then the ticket goes to `needs_triage`. Confidence below `CONFIDENCE_THRESHOLD` means no auto-routing. The prompt treats customer text as data, so an email can't tell the model to raise its own priority. |
| Priority | `app/pipeline/priority.py`, `config/triage.yaml` | Additive score (category base + signals + sentiment + customer tier + repeat contact) mapped to P1–P4. The breakdown is shown on the ticket. |
| Route | `app/pipeline/route.py`, `config/routing_rules.yaml` | The first matching rule picks the team and an assignment mode (`least_loaded`, `round_robin`, `account_owner`). Only active, on-shift agents get tickets. |
| Draft | `app/pipeline/draft.py`, `app/kb.py`, `kb/*.md` | BM25 search over the KB, then an LLM draft limited to the KB facts, with source ids checked against the articles retrieved. No draft for spam, security or legal tickets. |
| Escalate | `app/pipeline/escalate.py` | Pages on-call immediately for security, legal, outage, data-loss, P1, or a VIP with negative sentiment. A timer job raises overdue tickets one priority level (up to `max_sla_bumps`) and posts to Slack. |
| Review | `app/web.py`, `app/templates/` | Inbox sorted by priority and SLA. The ticket page has approve & send / edit / reject / regenerate, overrides, the score breakdown, model calls and the audit trail. |
| Measure | `/metrics`, `eval/run_eval.py` | Override rates, draft acceptance, SLA breaches, first-response time, invalid model outputs. Run the offline eval in CI. |

## Day-to-day configuration

- **Categories, signals, scoring, SLAs, escalation:** `config/triage.yaml`
- **Routing:** `config/routing_rules.yaml`
- **Teams and agents:** `python -m app.cli create-agent --team <name>`. The team names must match the routing rules (`oncall, security, sales, billing, support, tech, cx`).
- **Customer tiers and account owners:** the `customers` table. Sync it from your CRM or billing system.
- **Knowledge base:** add Markdown files to `kb/`, with an optional `categories:` line.

Restart the app and the worker after editing YAML or KB files.

## Commands

```powershell
python -m app.cli init-db
python -m app.cli create-agent --email a@x.com --name "Ann" --team billing
python -m app.cli poll-once               # poll all IMAP mailboxes now
python -m app.cli check-sla               # run the SLA job now
python -m app.cli reprocess-pending       # re-queue messages the pipeline never finished
python -m eval.run_eval --min-accuracy 0.9 --show-errors
python scripts/inspect_tickets.py         # one line per ticket
python scripts/smoke_test.py              # end-to-end HTTP test against a running server (needs seed-demo)
``
