"""Authentication, roles, host checks, rate limiting and audit helpers.

The default install is local and open, because binding to 127.0.0.1 is the
boundary. The moment you expose it, set API_TOKEN or create a key and turn
AUTH_REQUIRED on.
"""

import hashlib
import hmac
import secrets
import threading
import time

from . import db
from .config import cfg

ROLES = {"viewer": 1, "admin": 2, "owner": 3}
KEY_PREFIX = "sk-local-"


def hash_key(raw: str) -> str:
    return hashlib.sha256((raw or "").encode()).hexdigest()


def create_key(name: str, role: str = "admin") -> dict:
    role = role if role in ROLES else "admin"
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    row = db.add_api_key(name.strip()[:80] or "key", role, hash_key(raw), raw[:14])
    db.audit("key.create", f"{row['name']} role={role}")
    return {**row, "key": raw}


def verify(raw: str) -> dict | None:
    if not raw:
        return None
    if cfg.api_token and hmac.compare_digest(raw, cfg.api_token):
        return {"id": "token", "name": "api-token", "role": "owner"}
    row = db.key_by_hash(hash_key(raw))
    if not row:
        return None
    db.touch_api_key(row["id"])
    return {"id": row["id"], "name": row["name"], "role": row["role"]}


def auth_configured() -> bool:
    return bool(cfg.api_token) or db.has_api_keys()


def auth_required() -> bool:
    """Auth is on when API_TOKEN is set or AUTH_REQUIRED is true.

    Minting a key does NOT flip the switch on its own: that would lock the
    browser out mid-session the moment an admin created one. Keys are accepted
    as credentials whenever auth is on.
    """
    return cfg.auth_required or bool(cfg.api_token)


def check_host(host: str) -> bool:
    if not cfg.allowed_hosts or "*" in cfg.allowed_hosts:
        return True
    name = (host or "").split(":")[0].strip().lower()
    return name in {item.lower() for item in cfg.allowed_hosts}


def role_at_least(role: str, needed: str) -> bool:
    return ROLES.get(role, 0) >= ROLES.get(needed, 99)


class RateLimiter:
    """Per-actor fixed window. Small, in-process, good enough for one box."""

    def __init__(self, limit: int, window: int = 60) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        if self.limit <= 0:
            return True, 0
        now = time.time()
        with self._lock:
            count, started = self._hits.get(key, (0, now))
            if now - started > self.window:
                count, started = 0, now
            count += 1
            self._hits[key] = (count, started)
            remaining = max(self.limit - count, 0)
            return count <= self.limit, remaining

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter(cfg.rate_limit_per_min)


def actor_from(request) -> dict | None:
    raw = (request.headers.get("x-api-key") or "").strip()
    if not raw:
        header = request.headers.get("authorization") or ""
        if header.lower().startswith("bearer "):
            raw = header[7:].strip()
    if not raw:
        raw = (request.cookies.get("sa_key") or "").strip()
    return verify(raw)


def describe_auth() -> dict:
    return {
        "required": auth_required(),
        "configured": auth_configured(),
        "token_set": bool(cfg.api_token),
        "keys": len(db.list_api_keys()),
        "keys_without_auth": bool(db.has_api_keys()) and not (cfg.auth_required or cfg.api_token),
        "allowed_hosts": cfg.allowed_hosts,
        "rate_limit_per_min": cfg.rate_limit_per_min,
    }
