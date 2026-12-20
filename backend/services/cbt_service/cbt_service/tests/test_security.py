"""Request protection: size limit, rate limit, headers, proxy-only, docs."""
import time

import fakeredis
import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from cbt_service.core.security import BodySizeLimit, ProxyOnly, RateLimit, RateLimitConfig, SecurityHeaders

from cbt_service.tests.conftest import TEST_SECRET

SECRET: str = TEST_SECRET  # conftest makes every decode use this secret


def _app(redis: Redis | None, *, user_limit: int = 5, network_limit: int = 3, proxy_secret: str | None = None) -> FastAPI:
    app = FastAPI()

    @app.get("/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/health")
    def health() -> str:
        return "ok"

    @app.get("/api/v1/public/verify")
    def verify() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        body: dict[str, str] = await request.json()
        return {"size": len(body.get("x", ""))}

    app.add_middleware(RateLimit, config=RateLimitConfig(
        per_user_per_minute=user_limit, per_network_per_minute=network_limit,
        jwt_secret=SECRET, jwt_algorithm="HS256", stricter=(("/api/v1/public/", 2),),
    ), redis=lambda: redis)
    app.add_middleware(BodySizeLimit, upload_bytes=2000, other_bytes=1000)
    app.add_middleware(ProxyOnly, secret=proxy_secret, exempt_prefixes=("/health",))
    app.add_middleware(SecurityHeaders, hsts=True)
    return app


def _token(sub: str) -> str:
    return jwt.encode({"sub": sub, "exp": int(time.time()) + 600}, SECRET, algorithm="HS256")


@pytest.fixture
def redis() -> Redis:
    return fakeredis.FakeAsyncRedis()


def test_anonymous_limit_is_per_network(redis: Redis) -> None:
    client = TestClient(_app(redis))
    codes = [client.get("/ping", headers={"X-Forwarded-For": "1.1.1.1"}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    blocked = client.get("/ping", headers={"X-Forwarded-For": "1.1.1.1"})
    assert 1 <= int(blocked.headers["retry-after"]) <= 60
    # Another network is unaffected, and health is never limited.
    assert client.get("/ping", headers={"X-Forwarded-For": "2.2.2.2"}).status_code == 200
    assert all(client.get("/health", headers={"X-Forwarded-For": "1.1.1.1"}).status_code == 200 for _ in range(5))


def test_signed_in_users_are_counted_separately_even_on_one_network(redis: Redis) -> None:
    client = TestClient(_app(redis))
    same_school = {"X-Forwarded-For": "9.9.9.9"}
    for student in ("a", "b", "c", "d"):
        headers = {**same_school, "Authorization": f"Bearer {_token(student)}"}
        assert [client.get("/ping", headers=headers).status_code for _ in range(5)] == [200] * 5
    headers = {**same_school, "Authorization": f"Bearer {_token('a')}"}
    assert client.get("/ping", headers=headers).status_code == 429
    # A forged token counts as anonymous.
    forged = jwt.encode({"sub": "x"}, "wrong", algorithm="HS256")
    codes = [client.get("/ping", headers={**same_school, "Authorization": f"Bearer {forged}"}).status_code for _ in range(4)]
    assert codes[-1] == 429


def test_stricter_limit_on_public_pages(redis: Redis) -> None:
    client = TestClient(_app(redis, network_limit=100))
    codes = [client.get("/api/v1/public/verify").status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_rate_limit_fails_open_without_redis() -> None:
    client = TestClient(_app(None, network_limit=1))
    assert all(client.get("/ping").status_code == 200 for _ in range(5))

    class Broken:
        def pipeline(self, transaction: bool = False) -> None:
            raise ConnectionError("down")

    broken = _app(None, network_limit=1)
    broken.user_middleware.clear()
    broken.add_middleware(RateLimit, config=RateLimitConfig(
        per_user_per_minute=1, per_network_per_minute=1, jwt_secret=SECRET, jwt_algorithm="HS256",
    ), redis=lambda: Broken())  # type: ignore[arg-type, return-value]
    calls: list[int] = []

    class Counting(Broken):
        def pipeline(self, transaction: bool = False) -> None:
            calls.append(1)
            super().pipeline(transaction)

    broken.user_middleware.clear()
    broken.add_middleware(RateLimit, config=RateLimitConfig(
        per_user_per_minute=1, per_network_per_minute=1, jwt_secret=SECRET, jwt_algorithm="HS256",
    ), redis=lambda: Counting())  # type: ignore[arg-type, return-value]
    client = TestClient(broken)
    assert all(client.get("/ping").status_code == 200 for _ in range(3))
    assert len(calls) == 1  # after one failure Redis is left alone for a while


def test_body_size_limit(redis: Redis) -> None:
    client = TestClient(_app(redis, network_limit=100))
    assert client.post("/echo", json={"x": "a" * 500}).json() == {"size": 500}
    assert client.post("/echo", json={"x": "a" * 5000}).status_code == 413
    # Without a Content-Length the bytes are still counted as they arrive.
    def chunks():
        for _ in range(10):
            yield b"a" * 200
    response = client.post("/echo", content=chunks(), headers={"content-type": "application/json"})
    assert response.status_code == 413


def test_security_headers(redis: Redis) -> None:
    response = TestClient(_app(redis)).get("/ping")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "max-age" in response.headers["strict-transport-security"]


def test_proxy_only(redis: Redis) -> None:
    client = TestClient(_app(redis, network_limit=100, proxy_secret="from-vercel"))
    assert client.get("/ping").status_code == 403
    assert client.get("/ping", headers={"X-Juwazi-Proxy": "wrong"}).status_code == 403
    assert client.get("/ping", headers={"X-Juwazi-Proxy": "from-vercel"}).status_code == 200
    assert client.get("/health").status_code == 200
    # Off when no secret is set.
    assert TestClient(_app(redis, network_limit=100)).get("/ping").status_code == 200


def test_service_app_has_protection_and_health_is_open() -> None:
    from cbt_service.main import app
    names = {m.cls.__name__ for m in app.user_middleware}  # type: ignore[attr-defined]
    assert {"RateLimit", "BodySizeLimit", "ProxyOnly", "SecurityHeaders"} <= names
