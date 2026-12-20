"""
A synchronous Redis client for code running in worker threads (the database
services): clearing cached exam state after a commit, and taking an attempt's
buffered answers when it is submitted. Short timeouts: Redis being slow or down
must never hold up a database transaction for long.
"""
from redis import Redis

from cbt_service.core.settings import settings

sync_redis: Redis | None = None

if settings.REDIS_URL:
    sync_redis = Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=1,
        socket_timeout=1,
        socket_keepalive=True,
        health_check_interval=30,
    )
