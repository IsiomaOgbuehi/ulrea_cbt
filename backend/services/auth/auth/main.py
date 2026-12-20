from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from sqlmodel import SQLModel
from auth.api.v1.routes import auth, users, internal, cohorts, student, exam_subscriptions, platform_subscriptions, roles, billing, admin, external, referrals
from auth.api.v1.auth_routes import AuthRoutes
from auth.database.database import database_engine
from auth.core.migration_check import check_migrations
from starlette.concurrency import run_in_threadpool
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from redis.asyncio import Redis
from auth.utility.redis.redis_client import redis_client
from auth.utility.redis import redis_client as redis_module
from auth.core.settings import settings
from auth.core.security import BodySizeLimit, ProxyOnly, RateLimit, RateLimitConfig, SecurityHeaders
from alembic.config import Config
from alembic import command
import logging
import time

from auth.utility.password.password_harsher import PasswordHasher

def run_migrations():
    alembic_cfg = Config("alembic.ini")

    for i in range(5):
        try:
            command.upgrade(alembic_cfg, "head")
            logging.info("Migration successful")
            return
        except Exception as e:
            logging.warning(f"Retry {i+1} failed: {e}")
            time.sleep(3)

    raise RuntimeError("Migration failed after retries")

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # Run migrations before accepting requests
    # run_migrations()
    # print(PasswordHasher.create("red"))
    # Say plainly in the log if the database is behind the code's migrations.
    await run_in_threadpool(check_migrations, database_engine)

    # Startup
    try:
        await redis_client.ping()
        print("Redis connected successfully")
    except Exception as e:
        raise RuntimeError(f"Redis unavailable at startup: {e}")
    
    yield  # App runs here
    
    # Shutdown
    await redis_client.aclose()
    print("Redis connection closed")


IS_PRODUCTION: bool = settings.ENVIRONMENT == "production"
API: str = AuthRoutes.API_VERSION.value

app = FastAPI(
    title='Auth Service', lifespan=lifespan,
    # The API reference is for development: not published in production.
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)

# Payment providers call these directly (not through the web app's proxy) and
# retry on errors, so they're never rate limited or proxy-checked.
WEBHOOKS: tuple[str, ...] = (
    f"{API}/payments/webhook/",
    f"{API}/platform/webhook/",
    f"{API}/subscriptions/webhook/",
)
# Service-to-service calls (cbt -> auth) carry their own secret.
INTERNAL: str = f"{API}/internal"

# Request protection (last added runs first). See core/security.py.
if settings.RATE_LIMIT_PER_USER_PER_MINUTE or settings.RATE_LIMIT_PER_NETWORK_PER_MINUTE:
    app.add_middleware(
        RateLimit,
        config=RateLimitConfig(
            per_user_per_minute=settings.RATE_LIMIT_PER_USER_PER_MINUTE or 10**9,
            per_network_per_minute=settings.RATE_LIMIT_PER_NETWORK_PER_MINUTE or 10**9,
            jwt_secret=settings.JWT_SECRET, jwt_algorithm=settings.JWT_ALGORITHM,
            exempt_prefixes=("/health", "/docs", "/openapi.json", INTERNAL, *WEBHOOKS),
            # Endpoints that send email or OTPs: tighter, against spam and cost.
            stricter=(
                (f"{API}/auth/otp/request", 60),
                (f"{API}/users/forgot-password", 60),
                (f"{API}/auth/signup", 60),
            ),
        ),
        redis=lambda: redis_module.redis_client,
    )
app.add_middleware(BodySizeLimit, upload_bytes=12 * 1024 * 1024, other_bytes=2 * 1024 * 1024)
app.add_middleware(ProxyOnly, secret=settings.PROXY_SHARED_SECRET, exempt_prefixes=("/health", INTERNAL, *WEBHOOKS))
app.add_middleware(SecurityHeaders, hsts=IS_PRODUCTION)


@app.get("/health", include_in_schema=False)
async def health() -> PlainTextResponse:
    """For uptime monitors: 200 when the service is up."""
    return PlainTextResponse("ok")

app.include_router(auth.router, prefix=AuthRoutes.API_VERSION.value, tags=['auth'])
app.include_router(users.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(internal.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(cohorts.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(student.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(exam_subscriptions.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(platform_subscriptions.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(roles.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(billing.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(admin.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(external.router, prefix=AuthRoutes.API_VERSION.value)
app.include_router(referrals.router, prefix=AuthRoutes.API_VERSION.value)
