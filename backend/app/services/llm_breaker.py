"""
Shared circuit breaker for the configured text provider.

A 402 (account out of balance) or 401 (bad/revoked key) is account-wide: every
later call fails the same way until a human tops up or rotates the key. Retrying
per lead turned the 2026-09-30 balance outage into ~51k failing calls a day
(sync_pitch_decks re-verifying every unmatched deck every 30 minutes) and
burned assess_lead attempts/redrives on leads that had nothing wrong with them.

So one such response opens the breaker for settings.llm_outage_pause_seconds,
shared through Redis by the app, worker and worker-heavy containers. While it
is open, claude_agent raises LLMUnavailable without calling DeepSeek. When the
key expires, the next call is the probe: it either succeeds (closed again) or
re-opens the breaker for another pause. If Redis itself is unreachable the
breaker falls back to this process's own memory, so it still protects the
process that saw the 402.
"""
from __future__ import annotations
import time
from datetime import datetime, timezone

import redis

from app.config import settings

ACCOUNT_LEVEL_STATUSES = (401, 402)
_KEY = "llm:deepseek:circuit_open"
_OPENED_AT_KEY = "llm:deepseek:circuit_opened_at"
_GEMINI_KEY = "llm:gemini:circuit_open"
_GEMINI_OPENED_AT_KEY = "llm:gemini:circuit_opened_at"

_redis = None
_local_open_until = 0.0
_local_opened_at: str | None = None
_local_provider: str | None = None


class LLMUnavailable(RuntimeError):
    """The selected provider is unusable account-wide (no balance / bad key). Not a problem
    with the lead or prompt: callers should pause, not retry or fail the item."""


def active_provider() -> str:
    provider = settings.llm_provider.strip().lower() or "deepseek"
    if provider not in ("deepseek", "gemini"):
        raise ValueError("LLM_PROVIDER must be 'deepseek' or 'gemini'")
    return provider


def _keys(provider: str) -> tuple[str, str]:
    if provider == "gemini":
        return _GEMINI_KEY, _GEMINI_OPENED_AT_KEY
    return _KEY, _OPENED_AT_KEY


def _client() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(settings.redis_url)
    return _redis


def open_breaker(reason: str) -> None:
    global _local_open_until, _local_opened_at, _local_provider
    provider = active_provider()
    key, opened_at_key = _keys(provider)
    seconds = max(int(settings.llm_outage_pause_seconds), 1)
    _local_provider = provider
    _local_open_until = time.monotonic() + seconds
    _local_opened_at = datetime.now(timezone.utc).isoformat()
    try:
        client = _client()
        client.set(key, reason, ex=seconds)
        client.set(opened_at_key, _local_opened_at, ex=seconds)
    except Exception as exc:
        print(f"[llm_breaker] redis unavailable, breaker local to this process: {exc!r}")
    print(f"[llm_breaker] OPEN for {seconds}s: {reason}")


def open_reason() -> str | None:
    """The reason the breaker is open, or None when the provider may be called."""
    provider = active_provider()
    key, _ = _keys(provider)
    try:
        value = _client().get(key)
        if value is not None:
            return value.decode() if isinstance(value, bytes) else str(value)
        return None
    except Exception:
        if _local_provider == provider and time.monotonic() < _local_open_until:
            return f"{provider} paused (local breaker; redis unavailable)"
        return None


def opened_at() -> str | None:
    """ISO timestamp of when the currently-open breaker was opened, or None
    once it has closed. Used by GET /ops/queues -- see open_reason()."""
    provider = active_provider()
    _, opened_at_key = _keys(provider)
    try:
        value = _client().get(opened_at_key)
        if value is not None:
            return value.decode() if isinstance(value, bytes) else str(value)
        return None
    except Exception:
        if _local_provider == provider and time.monotonic() < _local_open_until:
            return _local_opened_at
        return None


def check() -> None:
    """Raise LLMUnavailable if the breaker is open."""
    reason = open_reason()
    if reason is not None:
        raise LLMUnavailable(reason)
