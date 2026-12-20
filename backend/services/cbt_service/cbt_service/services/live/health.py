"""What the uptime monitor and the logs see: database pool use, Redis, and the answer backlog."""
import asyncio
import logging
from typing import Any

from sqlalchemy.pool import QueuePool

from cbt_service.core.settings import settings
from cbt_service.database.database import database_engine
from cbt_service.services.live import buffer
from cbt_service.services.live.runtime import live_redis

log = logging.getLogger("cbt.health")

POOL_BUSY: float = 0.8          # 80% of connections in use: worth an alert
BACKLOG_BUSY: int = 5000        # attempts with answers waiting: the flusher is falling behind


def pool_use() -> dict[str, int]:
    pool = database_engine.pool
    if not isinstance(pool, QueuePool):
        return {"in_use": 0, "max": 0}
    return {"in_use": pool.checkedout(), "max": pool.size() + settings.DB_MAX_OVERFLOW}


async def snapshot() -> tuple[bool, dict[str, Any]]:
    """(healthy, details). Unhealthy: the database pool is nearly full or the
    answer backlog keeps growing. Redis down is "degraded": the app still works,
    on the database alone."""
    pool = pool_use()
    out: dict[str, Any] = {"database_pool": pool, "live_exam_redis": settings.LIVE_EXAM_REDIS}
    healthy = not (pool["max"] and pool["in_use"] >= POOL_BUSY * pool["max"])
    redis = live_redis()
    if redis is None:
        out["redis"] = "off"
    else:
        try:
            dirty, writing = await asyncio.wait_for(buffer.backlog(redis), timeout=1.0)
            out["redis"] = "ok"
            out["answers_waiting"] = {"attempts": dirty, "writes_under_way": writing}
            healthy = healthy and dirty < BACKLOG_BUSY
        except Exception:
            out["redis"] = "down (using the database)"
    out["status"] = "ok" if healthy else "busy"
    return healthy, out


async def log_forever(stop: asyncio.Event, every: float = 60.0) -> None:
    """One line a minute, and a WARNING when busy: for log-based alerts."""
    while not stop.is_set():
        try:
            healthy, details = await snapshot()
            (log.info if healthy else log.warning)("health %s", details)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except asyncio.TimeoutError:
            pass
