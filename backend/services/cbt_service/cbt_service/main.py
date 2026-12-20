import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from alembic.config import Config
from alembic import command
import logging
import time
from pathlib import Path
from collections.abc import AsyncGenerator

from fastapi.staticfiles import StaticFiles

from cbt_service.core.http_client import close_http_client, get_http_client
from cbt_service.core.settings import settings
from cbt_service.core.redis.redis_client import redis_client
from cbt_service.core.redis import redis_client as redis_module
from cbt_service.core.security import BodySizeLimit, ProxyOnly, RateLimit, RateLimitConfig, SecurityHeaders

from cbt_service.database.database import database_engine as engine
from cbt_service.core.migration_check import check_migrations
from starlette.concurrency import run_in_threadpool
from cbt_service.services.live import health as live_health
from cbt_service.services.live import invalidation as live_invalidation
from cbt_service.services.live.runtime import flush_forever
from cbt_service.api.v1.routes import subjects, items, exams, attempts, internal,violations, exam_violations, uploads, banks_topics, periods, difficulty_levels, marking, network, external, question_library, certificates, certificate_designs, badges, report_cards, transcripts, entered_results

logger: logging.Logger = logging.getLogger(__name__)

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


# @asynccontextmanager
# async def lifespan(app: FastAPI):
#     # Run migrations before accepting requests
#     # run_migrations()

#     get_http_client()                 # create at startup
#     # yield
#     await close_http_client()         # close on shutdown
#     await redis_client.aclose()       # redis-py >= 5.0.1; use .close() on older versions

#     # start up
#     try:
#         await redis_client.ping()
#         print("Redis connected successfully")
#     except Exception as e:
#         # raise RuntimeError(f"Redis unavailable at startup: {e}")
#         print(f"Redis unavailable at startup: {e}")
    
#     yield  # App runs here
    
#     # -------------------------
#     # SHUTDOWN
#     # -------------------------
#     try:
#         await redis_client.aclose()
#         logging.info("Redis connection closed")

#     except Exception as e:
#         logging.warning(f"Redis shutdown failed: {e}")

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # ---- STARTUP ----
    # Run migrations before accepting requests
    # run_migrations()

    # Say plainly in the log if the database is behind the code's migrations.
    await run_in_threadpool(check_migrations, engine)
    get_http_client()  # create the shared httpx client

    try:
        await redis_client.ping()
        logger.info("Redis connected successfully")
    except Exception as exc:
        # raise RuntimeError(f"Redis unavailable at startup: {exc}")
        logger.warning("Redis unavailable at startup: %s", exc)

    # Live exams: clear cached state on commits; write buffered answers; log health.
    live_invalidation.install()
    stop = asyncio.Event()
    background = [
        asyncio.create_task(flush_forever(stop), name="answer-flusher"),
        asyncio.create_task(live_health.log_forever(stop), name="health-log"),
    ]

    yield  # app runs here

    # ---- SHUTDOWN ----
    stop.set()
    await asyncio.gather(*background, return_exceptions=True)
    try:
        await close_http_client()
    except Exception as exc:
        logger.warning("HTTP client shutdown failed: %s", exc)

    try:
        await redis_client.aclose()
        logger.info("Redis connection closed")
    except Exception as exc:
        logger.warning("Redis shutdown failed: %s", exc)


IS_PRODUCTION: bool = settings.ENVIRONMENT == "production"

app = FastAPI(
    # The API reference is for development: not published in production.
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
    title="CBT Services",
    description="Manage subjects, questions, and bulk uploads for CBT platform. Create exams, Attempt exams.",
    version="1.0.0",
    lifespan=lifespan,
)


# Request protection (last added runs first): headers on everything, then the
# proxy check, the size limit and the rate limit. See core/security.py.
if settings.RATE_LIMIT_PER_USER_PER_MINUTE or settings.RATE_LIMIT_PER_NETWORK_PER_MINUTE:
    app.add_middleware(
        RateLimit,
        config=RateLimitConfig(
            per_user_per_minute=settings.RATE_LIMIT_PER_USER_PER_MINUTE or 10**9,
            per_network_per_minute=settings.RATE_LIMIT_PER_NETWORK_PER_MINUTE or 10**9,
            jwt_secret=settings.JWT_SECRET, jwt_algorithm=settings.JWT_ALGORITHM,
            exempt_prefixes=("/health", "/internal", "/docs", "/openapi.json", settings.MEDIA_URL_PATH),
            # Public verify pages: a stricter limit against scraping IDs.
            stricter=(("/api/v1/public/", 120),),
        ),
        redis=lambda: redis_module.redis_client,
    )
app.add_middleware(BodySizeLimit, upload_bytes=12 * 1024 * 1024, other_bytes=6 * 1024 * 1024)
app.add_middleware(
    ProxyOnly, secret=settings.PROXY_SHARED_SECRET,
    exempt_prefixes=("/health", "/internal", settings.MEDIA_URL_PATH),
)
app.add_middleware(SecurityHeaders, hsts=IS_PRODUCTION)


@app.get("/health", include_in_schema=False)
async def health() -> JSONResponse:
    """For uptime monitors: 200 "ok", or 503 "busy" (database pool nearly full,
    or buffered answers piling up). Redis being down shows as degraded, not busy:
    the app carries on using the database."""
    healthy, details = await live_health.snapshot()
    return JSONResponse(details, status_code=200 if healthy else 503)


# ITEM AND SUBJECT SERVICES
app.include_router(external.router, prefix="/api/v1")
app.include_router(question_library.router, prefix="/api/v1")
app.include_router(subjects.router, prefix="/api/v1")
app.include_router(items.router, prefix="/api/v1")
app.include_router(banks_topics.router, prefix="/api/v1")
app.include_router(periods.router, prefix="/api/v1")
app.include_router(difficulty_levels.router, prefix="/api/v1")
app.include_router(marking.router, prefix="/api/v1")


# Exam AND ATTEMPT SERVICES
app.include_router(exams.router, prefix="/api/v1")
app.include_router(attempts.router, prefix="/api/v1")
app.include_router(certificates.router, prefix="/api/v1")
app.include_router(certificate_designs.router, prefix="/api/v1")
app.include_router(badges.router, prefix="/api/v1")
app.include_router(report_cards.router, prefix="/api/v1")
app.include_router(transcripts.router, prefix="/api/v1")
app.include_router(entered_results.router, prefix="/api/v1")

# Internal
app.include_router(internal.router)

# Violations
app.include_router(violations.router, prefix="/api/v1")
app.include_router(exam_violations.router, prefix="/api/v1")

# Connection check before an exam
app.include_router(network.router, prefix="/api/v1")

# Uploaded media (question / option images)
app.include_router(uploads.router, prefix="/api/v1")

# Local storage: serve MEDIA_ROOT from this app. In production prefer letting
# nginx serve the folder (MEDIA_SERVE_LOCAL=false); see MEDIA_STORAGE.md.
if settings.STORAGE_BACKEND == "local" and settings.MEDIA_SERVE_LOCAL:
    media_root: Path = Path(settings.MEDIA_ROOT)
    media_root.mkdir(parents=True, exist_ok=True)
    app.mount(settings.MEDIA_URL_PATH, StaticFiles(directory=media_root), name="media")