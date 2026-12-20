"""
Stops password and security-answer guessing: after MAX_FAILURES wrong attempts
for one account (staff email or student access code) within WINDOW_SECONDS,
that account's sign-in is refused (429) until the window runs out. A correct
sign-in clears the count. Counted per account, not per network, so a whole
school signing in from one address is never locked out by one student.

Synchronous on purpose: the login handlers run in the thread pool. Fails open:
if Redis is unreachable nobody is locked out, and Redis is left alone for a
short while so each sign-in doesn't wait on its timeout.
"""
import hashlib
import logging
import time

from fastapi import HTTPException
from redis import Redis

from auth.core.settings import settings

log = logging.getLogger(__name__)

MAX_FAILURES: int = 10
WINDOW_SECONDS: int = 15 * 60
PAUSE_AFTER_FAILURE_SECONDS: float = 15.0

_client: Redis | None = (
    Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=1, socket_timeout=1)
    if settings.REDIS_URL else None
)
_paused_until: float = 0.0


def _key(kind: str, identifier: str) -> str:
    # Hashed: no emails or access codes stored in Redis.
    digest = hashlib.sha256(identifier.strip().lower().encode()).hexdigest()[:32]
    return f"login-fail:{kind}:{digest}"


def _redis() -> Redis | None:
    return _client if time.monotonic() >= _paused_until else None


def _pause(error: Exception) -> None:
    global _paused_until
    _paused_until = time.monotonic() + PAUSE_AFTER_FAILURE_SECONDS
    log.warning("Login guard paused for %ss: Redis unavailable (%s)", PAUSE_AFTER_FAILURE_SECONDS, error)


def ensure_allowed(kind: str, identifier: str) -> None:
    """429 with Retry-After when this account has had too many wrong attempts."""
    redis = _redis()
    if redis is None or not identifier:
        return
    try:
        key = _key(kind, identifier)
        raw = redis.get(key)
        count = int(str(raw)) if raw is not None else 0
        if count >= MAX_FAILURES:
            ttl = int(str(redis.ttl(key)))
            wait = ttl if ttl > 0 else WINDOW_SECONDS
            raise HTTPException(
                status_code=429,
                detail=f"Too many wrong attempts. Try again in {max(1, wait // 60)} minute(s).",
                headers={"Retry-After": str(wait)},
            )
    except HTTPException:
        raise
    except Exception as error:
        _pause(error)


def record_failure(kind: str, identifier: str) -> None:
    redis = _redis()
    if redis is None or not identifier:
        return
    try:
        key = _key(kind, identifier)
        pipe = redis.pipeline(transaction=False)
        pipe.incr(key)
        pipe.expire(key, WINDOW_SECONDS, nx=True)
        pipe.execute()
    except Exception as error:
        _pause(error)


def clear(kind: str, identifier: str) -> None:
    redis = _redis()
    if redis is None or not identifier:
        return
    try:
        redis.delete(_key(kind, identifier))
    except Exception as error:
        _pause(error)
