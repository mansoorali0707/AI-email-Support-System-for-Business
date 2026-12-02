"""Credentials for IMAP/SMTP: plain passwords or OAuth2 (XOAUTH2) tokens."""

import os
import threading
import time

import httpx

from app.yaml_config import OAuth2Config, ServerConfig

_token_cache: dict[tuple, tuple[str, float]] = {}
_lock = threading.Lock()


def _env(name: str | None, what: str) -> str:
    if not name:
        raise RuntimeError(f"Missing *_env setting for {what}")
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Environment variable {name} ({what}) is not set")
    return value


def get_password(server: ServerConfig) -> str:
    return _env(server.password_env, f"password for {server.username}")


def get_access_token(cfg: OAuth2Config) -> str:
    key = (cfg.token_url, cfg.client_id, cfg.grant, cfg.refresh_token_env, cfg.scope)
    with _lock:
        cached = _token_cache.get(key)
        if cached and cached[1] - 60 > time.time():
            return cached[0]

    data = {"client_id": cfg.client_id, "client_secret": _env(cfg.client_secret_env, "OAuth client secret")}
    if cfg.grant == "client_credentials":
        data["grant_type"] = "client_credentials"
    else:
        data["grant_type"] = "refresh_token"
        data["refresh_token"] = _env(cfg.refresh_token_env, "OAuth refresh token")
    if cfg.scope:
        data["scope"] = cfg.scope

    resp = httpx.post(cfg.token_url, data=data, timeout=30)
    if resp.status_code != 200:
        # Don't log the body verbatim: some providers echo request parameters.
        raise RuntimeError(f"OAuth token request failed with HTTP {resp.status_code}")
    payload = resp.json()
    token = payload["access_token"]
    expires_at = time.time() + int(payload.get("expires_in", 3600))
    with _lock:
        _token_cache[key] = (token, expires_at)
    return token


def xoauth2_string(username: str, token: str) -> str:
    return f"user={username}\x01auth=Bearer {token}\x01\x01"
