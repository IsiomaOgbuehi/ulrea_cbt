"""
Cached copies of what the busiest exam requests need, so a status poll or an
answer save doesn't query the database:

- an attempt's live state (whose it is, its status, deadline, violations);
- an exam's question ids (which answers belong to it).

Each copy carries the "version" it was built from: the attempt's version, the
exam's epoch and the global epoch, all bumped by invalidation.py when the
database changes them. A copy from an older version is ignored. The attempt
and global parts are read BEFORE loading from the database, so a change
committed in between can't be cached as current. (The exam part is read after,
as the exam isn't known until then: exam edits mid-exam are rare, and the copy
expires within META_TTL anyway.)
"""
import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from redis.asyncio import Redis

from cbt_service.database.models.attempt import AttemptModel
from cbt_service.database.models.enums.attempt_enum import AttemptStatus
from cbt_service.database.models.exam import ExamModel
from cbt_service.services.live import keys


def generation(started_at: datetime) -> int:
    """Identifies one run of an attempt: a reset or a practice retake starts a new one."""
    return int(started_at.timestamp() * 1000)


@dataclass(frozen=True)
class LiveAttempt:
    attempt_id: str
    student_id: str
    org_id: str
    exam_id: str
    status: str
    deadline: float | None       # epoch seconds; None while the clock is stopped
    stopped_for: int             # seconds left while the clock is stopped
    clock_started: bool
    violations: int
    max_violations: int | None
    gen: int
    version: str

    @property
    def open(self) -> bool:
        return self.status == AttemptStatus.STARTED.value

    def remaining(self, now: float) -> int:
        if not self.open:
            return 0
        if self.deadline is None:
            return self.stopped_for
        return max(0, int(self.deadline - now))

    def expired(self, now: float, slack: float = 0.0) -> bool:
        """Past (or within `slack` seconds of) the deadline while still open."""
        return self.open and self.deadline is not None and now >= self.deadline - slack


def build(attempt: AttemptModel, exam: ExamModel | None, violations: int, version: str,
          deadline: datetime | None, stopped_for: int, clock_started: bool) -> LiveAttempt:
    return LiveAttempt(
        attempt_id=str(attempt.id), student_id=str(attempt.student_id), org_id=str(attempt.org_id),
        exam_id=str(attempt.exam_id), status=attempt.status.value,
        deadline=deadline.timestamp() if deadline else None, stopped_for=stopped_for,
        clock_started=clock_started, violations=violations,
        max_violations=exam.max_violations if exam else None, gen=generation(attempt.started_at),
        version=version,
    )


def _version(attempt_v: str | None, exam_epoch: str | None, global_epoch: str | None) -> str:
    return f"{attempt_v or 0}.{exam_epoch or 0}.{global_epoch or 0}"


async def versions_before_load(redis: Redis, attempt_id: UUID | str) -> tuple[str | None, str | None]:
    """Read before loading from the database: (attempt version, global epoch)."""
    attempt_v, global_epoch = await redis.mget(keys.attempt_version(attempt_id), keys.GLOBAL_EPOCH)
    return keys.text(attempt_v), keys.text(global_epoch)


async def version_after_load(redis: Redis, exam_id: UUID | str, before: tuple[str | None, str | None]) -> str:
    exam_epoch: str | None = keys.text(await redis.get(keys.exam_epoch(exam_id)))
    return _version(before[0], exam_epoch, before[1])


async def exam_version(redis: Redis, exam_id: UUID | str) -> str:
    """For caching an exam's question ids."""
    exam_epoch, global_epoch = await redis.mget(keys.exam_epoch(exam_id), keys.GLOBAL_EPOCH)
    return f"{keys.text(exam_epoch) or 0}.{keys.text(global_epoch) or 0}"


async def read_attempt(redis: Redis, attempt_id: UUID | str) -> LiveAttempt | None:
    """The cached copy, if there is one and it's current."""
    raw: str | None = keys.text(await redis.get(keys.meta(attempt_id)))
    if raw is None:
        return None
    try:
        data: dict[str, Any] = json.loads(raw)
        cached = LiveAttempt(**data)
    except (ValueError, TypeError):
        return None
    attempt_v, exam_epoch, global_epoch = await redis.mget(
        keys.attempt_version(attempt_id), keys.exam_epoch(cached.exam_id), keys.GLOBAL_EPOCH,
    )
    if cached.version != _version(keys.text(attempt_v), keys.text(exam_epoch), keys.text(global_epoch)):
        return None
    return cached


async def store_attempt(redis: Redis, live: LiveAttempt) -> None:
    await redis.set(keys.meta(live.attempt_id), json.dumps(asdict(live)), ex=keys.META_TTL)


async def read_exam_items(redis: Redis, exam_id: UUID | str, ver: str) -> dict[str, str] | None:
    """item id -> exam item id, for the exam's questions."""
    raw: str | None = keys.text(await redis.get(keys.exam_items(exam_id, ver)))
    return json.loads(raw) if raw else None


async def store_exam_items(redis: Redis, exam_id: UUID | str, ver: str, items: dict[str, str]) -> None:
    await redis.set(keys.exam_items(exam_id, ver), json.dumps(items), ex=keys.ITEMS_TTL)


def now() -> float:
    return time.time()
