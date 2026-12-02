"""Offline stand-in for an LLM (LLM_PROVIDER=fake). Keyword heuristics only.

Lets you run the whole pipeline, UI and eval without an API key. Accuracy is far below a
real model; never use it in production (the config refuses fake in APP_ENV=prod).
"""

import json
import re

KEYWORDS: dict[str, list[str]] = {
    "spam": ["seo", "backlink", "crypto", "casino", "guest post", "unsubscribe", "lottery", "viagra", "rank #1", "web design services"],
    "billing": ["invoice", "charged", "charge", "refund", "billing", "payment", "card", "subscription", "receipt", "vat", "overcharged"],
    "account_access": ["password", "login", "log in", "sign in", "2fa", "locked out", "reset link", "two-factor"],
    "technical_issue": ["error", "bug", "crash", "not working", "broken", "down", "500", "timeout", "api", "fails", "outage", "slow", "sync"],
    "sales_enquiry": ["pricing", "quote", "demo", "enterprise plan", "seats", "purchase", "trial", "discount", "licen"],
    "complaint": ["disappointed", "unacceptable", "terrible", "worst", "complaint", "rude", "angry", "ridiculous", "fed up"],
    "feature_request": ["feature request", "would be great", "could you add", "suggestion", "wish", "please add"],
}

SIGNALS: dict[str, list[str]] = {
    "outage": ["down", "outage", "not loading", "completely broken", "production is", "all users"],
    "security": ["hacked", "breach", "compromised", "vulnerability", "phishing", "unauthorized access"],
    "legal_threat": ["lawyer", "lawsuit", "legal action", "sue ", "attorney", "chargeback", "regulator"],
    "churn_threat": ["cancel", "switch to", "competitor", "leaving", "close my account"],
    "deadline": ["by tomorrow", "deadline", "by friday", "asap", "urgent", "end of day"],
    "payment_failed": ["payment failed", "card declined", "double charged", "charged twice", "overcharged"],
    "data_loss": ["lost data", "data loss", "deleted all", "data is gone", "missing data"],
}

NEG = ["unacceptable", "terrible", "angry", "worst", "ridiculous", "furious", "fed up", "disappointed", "awful"]
POS = ["thanks", "thank you", "great", "love", "appreciate"]


def _section(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", text, re.S)
    return m.group(1) if m else ""


def _classify(user: str) -> dict:
    msg = _section(user, "customer_message") or user
    low = msg.lower()
    scores = {c: sum(low.count(k) for k in kws) for c, kws in KEYWORDS.items()}
    best = max(scores, key=scores.get)
    total = sum(scores.values())
    if scores[best] == 0:
        category, confidence = "other", 0.5
    else:
        category = best
        confidence = round(min(0.95, 0.55 + 0.4 * scores[best] / max(total, 1)), 2)

    signals = [sig for sig, kws in SIGNALS.items() if any(k in low for k in kws)]
    neg = sum(low.count(w) for w in NEG) + (1 if signals else 0) + low.count("!!")
    sentiment = "very_negative" if neg >= 3 else "negative" if neg >= 1 else "positive" if any(w in low for w in POS) else "neutral"

    body = msg.split("\n\n", 1)[-1].strip()
    summary = re.sub(r"\s+", " ", body)[:140]
    action = (
        "refund" if "refund" in low else
        "cancel" if "cancel" in low else
        "access" if category == "account_access" else
        "fix" if category == "technical_issue" else
        "purchase" if category == "sales_enquiry" else "info"
    )
    return {
        "category": category,
        "subcategory": "",
        "confidence": confidence,
        "sentiment": sentiment,
        "urgency_signals": signals,
        "language": "en",
        "summary": summary or "(empty message)",
        "entities": {
            "order_ids": re.findall(r"\b(?:order|ord)[\s#:-]*([A-Z0-9-]{4,})", msg, re.I),
            "invoice_ids": re.findall(r"\b(?:invoice|inv)[\s#:-]*([A-Z0-9-]{4,})", msg, re.I),
            "account_id": None,
            "product": None,
            "error_messages": re.findall(r"(?:error|exception)[:\s]+([^\n.]{3,80})", msg, re.I)[:3],
            "amounts": re.findall(r"[$€£]\s?\d[\d,.]*", msg),
            "dates": [],
            "requested_action": action,
        },
    }


def _draft(user: str) -> dict:
    try:
        ticket = json.loads(_section(user, "ticket"))
    except ValueError:
        ticket = {}
    articles = re.findall(r'<article id="([^"]+)" title="([^"]+)">\s*(.*?)</article>', user, re.S)
    name = (ticket.get("customer_name") or "").split(" ")[0] or "there"
    if articles:
        aid, title, text = articles[0]
        para = next((p.strip() for p in text.split("\n\n") if p.strip() and not p.startswith("#")), "")
        reply = (
            f"Hi {name},\n\nThanks for getting in touch. {para}\n\n"
            f"More detail is in our article \"{title}\". If this doesn't solve it, just reply to this email "
            "and we'll take it from there.\n\nBest regards,\nThe Support Team"
        )
        return {"reply": reply, "used_sources": [aid], "needs_clarification": False}
    reply = (
        f"Hi {name},\n\nThanks for reaching out. So we can help quickly, could you share any relevant "
        "details (account email, order or invoice number, screenshots of any error)? A specialist will "
        "follow up shortly.\n\nBest regards,\nThe Support Team"
    )
    return {"reply": reply, "used_sources": [], "needs_clarification": True}


def complete(name: str, user: str) -> str:
    if name == "classification":
        return json.dumps(_classify(user))
    if name == "draft_reply":
        return json.dumps(_draft(user))
    raise ValueError(f"fake LLM has no handler for {name}")
