"""
Request-level protection shared by the services (this file is duplicated in
auth/core/security.py and cbt_service/core/security.py; keep them the same).

- BodySizeLimit: refuses oversized requests (413) while they stream in, before
  anything reads them into memory.
- RateLimit: requests per minute per signed-in user, or per network for
  anonymous requests (429 + Retry-After). Schools share one network address, so
  per-network limits are high: they stop floods, not classrooms. Fails open if
  Redis is down.
- SecurityHeaders: nosniff, no framing, no referrer, HSTS in production.
- ProxyOnly (optional): with a shared secret set, only requests that came
  through the web app's proxy (which adds the secret) are served, so the
  backends can't be hit directly and the edge's DDoS protection can't be
  bypassed. Health checks, service-to-service routes and payment webhooks are
  exempt.

SQL injection: every query goes through SQLAlchemy/SQLModel with bound
parameters; never build SQL from strings (no f-strings in text()).
"""
import hmac
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import jwt
from redis.asyncio import Redis
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

def _header(scope: Scope, name: bytes) -> str | None:
    for k, v in scope.get("headers") or []:
        if k.lower() == name:
            return v.decode("latin-1")
    return None


def client_ip(scope: Scope) -> str:
    """The first address in X-Forwarded-For (set by the edge in front of the
    service), else the socket's. Only trust it behind a proxy you control."""
    forwarded = _header(scope, b"x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


async def _reply(send: Send, status: int, body: bytes, headers: Iterable[tuple[bytes, bytes]] = ()) -> None:
    await send({
        "type": "http.response.start", "status": status,
        "headers": [(b"content-type", b"application/json"), *headers],
    })
    await send({"type": "http.response.body", "body": body})


def _exempt(path: str, prefixes: Iterable[str]) -> bool:
    return any(path.startswith(p) for p in prefixes)


# ------------------------------------------------------------ body size

class BodySizeLimit:
    """413 for bodies over the limit: multipart (uploads) up to `upload_bytes`,
    anything else up to `other_bytes`. Counts bytes as they arrive, so a missing
    or false Content-Length doesn't get around it."""

    def __init__(self, app: ASGIApp, *, upload_bytes: int, other_bytes: int) -> None:
        self.app, self.upload_bytes, self.other_bytes = app, upload_bytes, other_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        content_type = (_header(scope, b"content-type") or "").lower()
        limit = self.upload_bytes if content_type.startswith("multipart/") else self.other_bytes
        declared = _header(scope, b"content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            await _reply(send, 413, b'{"detail":"This request is too large."}')
            return
        received = 0
        started = False

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _TooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted, tracking_send)
        except _TooLarge:
            if not started:
                await _reply(send, 413, b'{"detail":"This request is too large."}')


class _TooLarge(HTTPException):
    """An HTTPException so FastAPI's body parsing passes it on as a 413
    instead of turning it into "error parsing the body" (400)."""

    def __init__(self) -> None:
        super().__init__(status_code=413, detail="This request is too large.")


# ------------------------------------------------------------ rate limit

@dataclass
class RateLimitConfig:
    per_user_per_minute: int            # signed-in (key: the token's user)
    per_network_per_minute: int         # anonymous (key: network address)
    jwt_secret: str
    jwt_algorithm: str
    exempt_prefixes: tuple[str, ...] = ("/health", "/docs", "/openapi.json")
    # Heavier limits for some paths, per user or network: (prefix, per minute).
    stricter: tuple[tuple[str, int], ...] = field(default_factory=tuple)


class RateLimit:
    """Fixed one-minute windows in Redis. Fails open: Redis trouble never blocks
    anyone, and after a failure Redis is skipped for a while so requests don't
    each wait on its timeout."""

    PAUSE_AFTER_FAILURE_SECONDS: float = 15.0

    def __init__(self, app: ASGIApp, *, config: RateLimitConfig, redis: Callable[[], Redis | None]) -> None:
        self.app, self.config, self.redis = app, config, redis
        self._paused_until: float = 0.0

    def _who(self, scope: Scope) -> tuple[str, int]:
        auth = _header(scope, b"authorization") or ""
        if auth.lower().startswith("bearer "):
            try:
                payload = jwt.decode(auth[7:], self.config.jwt_secret, algorithms=[self.config.jwt_algorithm])
                if payload.get("sub"):
                    return f"u:{payload['sub']}", self.config.per_user_per_minute
            except Exception:  # bad, expired or forged token: treat as anonymous
                pass
        return f"n:{client_ip(scope)}", self.config.per_network_per_minute

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope.get("path", "")
        if scope["type"] != "http" or _exempt(path, self.config.exempt_prefixes):
            await self.app(scope, receive, send)
            return
        redis = self.redis()
        if redis is not None and time.monotonic() >= self._paused_until:
            who, limit = self._who(scope)
            window = int(time.time() // 60)
            checks: list[tuple[str, int]] = [(f"rl:{who}:{window}", limit)]
            for prefix, per_minute in self.config.stricter:
                if path.startswith(prefix):
                    checks.append((f"rl:{who}:{prefix}:{window}", per_minute))
            try:
                pipe = redis.pipeline(transaction=False)
                for key, _ in checks:
                    pipe.incr(key)
                    pipe.expire(key, 90)
                results = await pipe.execute()
                counts = results[0::2]
                if any(int(c) > lim for c, (_, lim) in zip(counts, checks)):
                    wait = 60 - int(time.time()) % 60
                    await _reply(send, 429, b'{"detail":"Too many requests. Please wait a moment and try again."}',
                                 [(b"retry-after", str(max(1, wait)).encode())])
                    return
            except Exception:
                self._paused_until = time.monotonic() + self.PAUSE_AFTER_FAILURE_SECONDS
                log.warning("Rate limiting paused for %ss: Redis unavailable", self.PAUSE_AFTER_FAILURE_SECONDS)
        await self.app(scope, receive, send)


# ------------------------------------------------------------ headers

class SecurityHeaders:
    def __init__(self, app: ASGIApp, *, hsts: bool) -> None:
        self.app, self.hsts = app, hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                extra: list[tuple[bytes, bytes]] = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                ]
                if self.hsts:
                    extra.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
                headers.extend((k, v) for k, v in extra if k not in present)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, with_headers)


# ------------------------------------------------------------ only through the proxy

PROXY_HEADER: bytes = b"x-juwazi-proxy"


class ProxyOnly:
    """With a secret configured, refuse (403) requests that didn't come through
    the web app's proxy, except the exempt paths."""

    def __init__(self, app: ASGIApp, *, secret: str | None, exempt_prefixes: tuple[str, ...]) -> None:
        self.app, self.secret, self.exempt = app, secret, exempt_prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.secret or scope["type"] != "http" or _exempt(scope.get("path", ""), self.exempt):
            await self.app(scope, receive, send)
            return
        given = _header(scope, PROXY_HEADER) or ""
        if not hmac.compare_digest(given, self.secret):
            await _reply(send, 403, b'{"detail":"Forbidden."}')
            return
        await self.app(scope, receive, send)
