"""
Live exam plumbing used by the routes and the app's startup: which Redis client
to use, the background flusher, and the waiting room for attempt starts.
"""
import asyncio
import logging
import math
import time
from uuid import UUID

from redis.asyncio import Redis
from sqlmodel import Session

from cbt_service.core.redis import redis_client as redis_module
from cbt_service.core.settings import settings
from cbt_service.database.database import database_engine
from cbt_service.services.live import buffer, keys

log = logging.getLogger(__name__)

RECOVER_EVERY: float = 30.0


def live_redis() -> Redis | None:
    """The Redis client for live exams, or None (off, or not configured): use the database."""
    if not settings.LIVE_EXAM_REDIS:
        return None
    return redis_module.redis_client


def _write(batches: buffer.Batches) -> int:
    from cbt_service.services.attempt_service import AttemptService   # avoids an import cycle
    with Session(database_engine, expire_on_commit=False) as session:
        return AttemptService.write_buffered(session, batches)


async def flush_forever(stop: asyncio.Event) -> None:
    """Write buffered answers every ANSWER_FLUSH_SECONDS until the app stops."""
    last_recover = 0.0
    while not stop.is_set():
        redis = live_redis()
        if redis is not None:
            try:
                handled = await buffer.flush_once(redis, _write)
                if time.monotonic() - last_recover > RECOVER_EVERY:
                    last_recover = time.monotonic()
                    await buffer.recover_stale(redis)
                if handled >= buffer.TAKE_AT_ONCE:
                    continue                      # more waiting: go again straight away
            except Exception:
                log.warning("Answer flusher couldn't reach Redis; retrying", exc_info=True)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.ANSWER_FLUSH_SECONDS)
        except asyncio.TimeoutError:
            pass
    # Shutting down: one last round so nothing waits for another replica.
    redis = live_redis()
    if redis is not None:
        try:
            await buffer.flush_once(redis, _write)
        except Exception:
            log.warning("Final answer flush failed; another replica will write them", exc_info=True)


async def start_wait_seconds(exam_id: UUID) -> int:
    """0 to start now; otherwise how long to wait (the exam's starts this second are used up).
    Fails open: Redis trouble never stops anyone starting."""
    rate = settings.ATTEMPT_STARTS_PER_SECOND
    redis = live_redis()
    if rate <= 0 or redis is None:
        return 0
    second = int(time.time())
    key = keys.starts(exam_id, second)
    try:
        pipe = redis.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, 5)
        count, _ = await pipe.execute()
    except Exception:
        return 0
    over = int(count) - rate
    return 0 if over <= 0 else max(1, math.ceil(over / rate))
