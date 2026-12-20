"""
Answers buffered in Redis, written to Postgres in bulk.

A save puts each answer in the attempt's hash (live:ans:<attempt>, newest per
question wins) and marks the attempt dirty. Every ANSWER_FLUSH_SECONDS each
replica's flusher takes a few hundred dirty attempts and writes all their
answers in one transaction.

Taking is safe with several replicas and crashes:
- SPOP hands each dirty attempt to one flusher;
- RENAME moves its answers aside atomically (new saves start a fresh hash);
- the answers are deleted only after the database commit; if the write fails
  they go back (without overwriting anything newer) and are retried;
- if a replica dies mid-write, recover_stale() puts its answers back after
  STALE_SECONDS.

Each answer carries when it arrived ("at", ms) and which run of the attempt it
belongs to ("gen"), so a slow write can't overwrite a newer answer, and a reset
or a practice retake never brings back answers from before it.
"""
import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any
from uuid import UUID, uuid4

from redis import Redis as SyncRedis
from redis.asyncio import Redis
from starlette.concurrency import run_in_threadpool

from cbt_service.core.redis.sync_client import sync_redis
from cbt_service.core.settings import settings
from cbt_service.services.live import keys

log = logging.getLogger(__name__)

Entry = dict[str, Any]                 # item_id, exam_item_id, answer, time_spent_seconds, is_flagged, at, gen
Batches = dict[UUID, list[Entry]]
STALE_SECONDS: int = 120
TAKE_AT_ONCE: int = 500


def now_ms() -> int:
    return int(time.time() * 1000)


def _decode(raw: Mapping[bytes | str, bytes | str]) -> list[Entry]:
    out: list[Entry] = []
    for value in keys.texts(raw).values():
        try:
            out.append(json.loads(value))
        except ValueError:
            continue
    return out


def _attempt_of(processing_key: str) -> UUID | None:
    # live:ans-proc:<attempt>:<token>
    try:
        return UUID(processing_key.split(":")[2])
    except (IndexError, ValueError):
        return None


# ------------------------------------------------------------ saving (async, in the request)

async def put(redis: Redis, attempt_id: UUID, entries: list[Entry]) -> None:
    key = keys.answers(attempt_id)
    pipe = redis.pipeline(transaction=True)
    pipe.hset(key, mapping={str(e["item_id"]): json.dumps(e) for e in entries})
    pipe.expire(key, keys.BUFFER_TTL)
    pipe.sadd(keys.DIRTY, str(attempt_id))
    await pipe.execute()


async def pending(redis: Redis, attempt_id: UUID) -> dict[str, Entry]:
    """Answers received but not yet written (to show after a page reload)."""
    return {str(e["item_id"]): e for e in _decode(await redis.hgetall(keys.answers(attempt_id)))}


# ------------------------------------------------------------ writing (the flusher)

async def _restore(redis: Redis, taken: dict[UUID, tuple[str, list[Entry]]]) -> None:
    """Put answers back for another try, without overwriting newer ones."""
    pipe = redis.pipeline(transaction=False)
    for attempt_id, (proc_key, entries) in taken.items():
        for e in entries:
            pipe.hsetnx(keys.answers(attempt_id), str(e["item_id"]), json.dumps(e))
        pipe.expire(keys.answers(attempt_id), keys.BUFFER_TTL)
        pipe.sadd(keys.DIRTY, str(attempt_id))
        pipe.delete(proc_key)
        pipe.zrem(keys.PROCESSING, proc_key)
    await pipe.execute()


async def flush_once(redis: Redis, write: Callable[[Batches], int], limit: int = TAKE_AT_ONCE) -> int:
    """Write a round of buffered answers; returns how many attempts were handled."""
    popped = await redis.spop(keys.DIRTY, limit) or []
    ids: list[str] = [str(keys.text(i)) for i in popped] if isinstance(popped, (list, set)) else []
    if not ids:
        return 0
    token = uuid4().hex
    pipe = redis.pipeline(transaction=False)
    for a in ids:
        pipe.rename(keys.answers(a), keys.processing(a, token))
    renamed = await pipe.execute(raise_on_error=False)
    moved: list[str] = [a for a, ok in zip(ids, renamed) if ok is True]   # an error: nothing buffered any more
    if not moved:
        return 0
    stamp = time.time()
    pipe = redis.pipeline(transaction=False)
    pipe.zadd(keys.PROCESSING, {keys.processing(a, token): stamp for a in moved})
    for a in moved:
        pipe.hgetall(keys.processing(a, token))
    results = await pipe.execute()
    taken: dict[UUID, tuple[str, list[Entry]]] = {
        UUID(a): (keys.processing(a, token), _decode(raw)) for a, raw in zip(moved, results[1:])
    }
    try:
        await run_in_threadpool(write, {a: entries for a, (_, entries) in taken.items()})
    except Exception:
        log.exception("Writing buffered answers failed; they stay in Redis and will be retried")
        await _restore(redis, taken)
        return 0
    pipe = redis.pipeline(transaction=False)
    for proc_key, _ in taken.values():
        pipe.delete(proc_key)
    pipe.zrem(keys.PROCESSING, *(p for p, _ in taken.values()))
    await pipe.execute()
    return len(taken)


async def recover_stale(redis: Redis, older_than: int = STALE_SECONDS) -> int:
    """Answers a replica took but never confirmed writing (it crashed): put them back."""
    stale: list[str] = [
        str(keys.text(k)) for k in await redis.zrangebyscore(keys.PROCESSING, 0, time.time() - older_than)  # type: ignore[union-attr]
    ]
    restored: dict[UUID, tuple[str, list[Entry]]] = {}
    for proc_key in stale:
        attempt_id = _attempt_of(proc_key)
        if attempt_id is None:
            await redis.zrem(keys.PROCESSING, proc_key)
            continue
        restored[attempt_id] = (proc_key, _decode(await redis.hgetall(proc_key)))
    if restored:
        log.warning("Recovered buffered answers for %d attempts from an unfinished write", len(restored))
        await _restore(redis, restored)
    return len(restored)


async def backlog(redis: Redis) -> tuple[int, int]:
    """(attempts waiting to be written, writes under way)."""
    pipe = redis.pipeline(transaction=False)
    pipe.scard(keys.DIRTY)
    pipe.zcard(keys.PROCESSING)
    dirty, processing = await pipe.execute()
    return int(dirty), int(processing)


# ------------------------------------------------------------ submitting (sync, in the database thread)

def _client() -> SyncRedis | None:
    return sync_redis if settings.LIVE_EXAM_REDIS else None


def take_sync(attempt_id: UUID) -> tuple[list[Entry], str | None]:
    """Move an attempt's buffered answers aside to write them now (on submit).
    Returns (answers, key to confirm with ack_sync); ([], None) if none or Redis is down."""
    redis = _client()
    if redis is None:
        return [], None
    proc_key = keys.processing(attempt_id, uuid4().hex)
    try:
        try:
            redis.rename(keys.answers(attempt_id), proc_key)
        except Exception as e:                  # "no such key": nothing buffered
            if "no such key" in str(e).lower():
                return [], None
            raise
        redis.zadd(keys.PROCESSING, {proc_key: time.time()})
        return _decode(redis.hgetall(proc_key)), proc_key
    except Exception:
        log.warning("Couldn't take buffered answers for %s; the flusher will write them", attempt_id, exc_info=True)
        return [], None


def ack_sync(proc_key: str | None) -> None:
    redis = _client()
    if redis is None or proc_key is None:
        return
    try:
        pipe = redis.pipeline(transaction=False)
        pipe.delete(proc_key)
        pipe.zrem(keys.PROCESSING, proc_key)
        pipe.execute()
    except Exception:
        log.warning("Couldn't confirm written answers (%s); they may be written twice, harmlessly", proc_key)


def pending_sync(attempt_id: UUID) -> dict[str, Entry]:
    redis = _client()
    if redis is None:
        return {}
    try:
        return {str(e["item_id"]): e for e in _decode(redis.hgetall(keys.answers(attempt_id)))}
    except Exception:
        return {}
