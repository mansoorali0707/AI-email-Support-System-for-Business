"""Provider-agnostic LLM client that returns JSON matching a schema.

- openai:    any OpenAI-compatible /chat/completions endpoint (json_schema response format,
             falls back to json_object for servers that don't support schemas)
- anthropic: Anthropic Messages API, structured output via a forced tool call
- fake:      offline heuristics for local development and demos (see app/llm/fake.py)
"""

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)

RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}


class LLMError(RuntimeError):
    pass


@dataclass
class LLMResult:
    text: str            # raw JSON text returned by the model
    provider: str
    model: str
    latency_ms: int


def _post(url: str, headers: dict, body: dict, timeout: float) -> httpx.Response:
    delay = 2.0
    for attempt in range(4):
        try:
            resp = httpx.post(url, headers=headers, json=body, timeout=timeout)
        except httpx.TransportError as exc:
            if attempt == 3:
                raise LLMError(f"LLM request failed: {type(exc).__name__}") from exc
        else:
            if resp.status_code not in RETRY_STATUS or attempt == 3:
                return resp
            retry_after = resp.headers.get("retry-after")
            if retry_after and retry_after.isdigit():
                delay = max(delay, float(retry_after))
        time.sleep(min(delay, 30))
        delay *= 2
    raise LLMError("unreachable")


def _openai(system: str, user: str, name: str, schema: dict, max_tokens: int) -> str:
    s = get_settings()
    base = (s.llm_base_url or "https://api.openai.com/v1").rstrip("/")
    headers = {"Authorization": f"Bearer {s.llm_api_key}"} if s.llm_api_key else {}
    body: dict[str, Any] = {
        "model": s.llm_model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_completion_tokens": max_tokens,
        "response_format": {"type": "json_schema", "json_schema": {"name": name, "schema": schema, "strict": True}},
    }
    if s.llm_send_temperature:
        body["temperature"] = 0
    resp = _post(f"{base}/chat/completions", headers, body, s.llm_timeout_seconds)
    if resp.status_code == 400:
        # Older OpenAI-compatible servers: no json_schema and/or no max_completion_tokens.
        body["response_format"] = {"type": "json_object"}
        body["max_tokens"] = body.pop("max_completion_tokens")
        body["messages"][0]["content"] = system + "\n\nReturn only a JSON object matching this JSON schema:\n" + json.dumps(schema)
        resp = _post(f"{base}/chat/completions", headers, body, s.llm_timeout_seconds)
    if resp.status_code != 200:
        raise LLMError(f"LLM HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json()["choices"][0]["message"]["content"] or ""


def _anthropic(system: str, user: str, name: str, schema: dict, max_tokens: int) -> str:
    s = get_settings()
    base = (s.llm_base_url or "https://api.anthropic.com").rstrip("/")
    headers = {"x-api-key": s.llm_api_key, "anthropic-version": "2023-06-01"}
    body: dict[str, Any] = {
        "model": s.llm_model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "tools": [{"name": name, "description": f"Return the {name} result.", "input_schema": schema}],
        "tool_choice": {"type": "tool", "name": name},
    }
    if s.llm_send_temperature:
        body["temperature"] = 0
    resp = _post(f"{base}/v1/messages", headers, body, s.llm_timeout_seconds)
    if resp.status_code != 200:
        raise LLMError(f"LLM HTTP {resp.status_code}: {resp.text[:300]}")
    for block in resp.json().get("content", []):
        if block.get("type") == "tool_use":
            return json.dumps(block.get("input", {}))
    raise LLMError("Anthropic response contained no tool_use block")


def complete_json(system: str, user: str, name: str, schema: dict, max_tokens: int = 1500) -> LLMResult:
    s = get_settings()
    start = time.monotonic()
    if s.llm_provider == "openai":
        text = _openai(system, user, name, schema, max_tokens)
    elif s.llm_provider == "anthropic":
        text = _anthropic(system, user, name, schema, max_tokens)
    else:
        from app.llm import fake

        text = fake.complete(name, user)
    return LLMResult(
        text=text,
        provider=s.llm_provider,
        model=s.llm_model or "heuristic",
        latency_ms=int((time.monotonic() - start) * 1000),
    )


def parse_json(text: str) -> dict:
    """Parse model output, tolerating ```json fences some models add."""
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("{"):] if "{" in t else t
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in model output")
    return json.loads(t[start : end + 1])
