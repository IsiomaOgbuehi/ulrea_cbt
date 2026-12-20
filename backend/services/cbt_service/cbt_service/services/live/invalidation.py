"""
Clear cached exam state whenever the database changes it: after every commit
that touched an attempt, an exam, an exam's questions or a violation. Hooked on
the Session class, so it covers every code path without each one remembering.

Bulk UPDATE/DELETE statements on those tables (extra time for a whole exam,
replacing an exam's questions) don't say which rows they hit, so they bump a
global epoch that makes every cached copy stale at once. They're rare.

If Redis can't be reached the cached copies simply expire (META_TTL): a short,
bounded window, and Redis being down means the cache isn't being read anyway.
"""
import logging
from typing import Any
from uuid import UUID

from sqlalchemy import Delete, Update, event
from sqlalchemy.orm import ORMExecuteState
from sqlmodel import Session

from cbt_service.core.redis.sync_client import sync_redis
from cbt_service.core.settings import settings
from cbt_service.database.models.attempt import AttemptModel
from cbt_service.database.models.exam import ExamItem, ExamModel, ExamSection
from cbt_service.database.models.violation import ExamViolation
from cbt_service.services.live import keys

log = logging.getLogger(__name__)

_ATTEMPTS = "live_attempts"
_EXAMS = "live_exams"
_ALL = "live_all"
BULK_TABLES: frozenset[str] = frozenset({
    AttemptModel.__tablename__, ExamModel.__tablename__, ExamItem.__tablename__,  # type: ignore[attr-defined]
    ExamSection.__tablename__, ExamViolation.__tablename__,  # type: ignore[attr-defined]
})


def _collect(session: Session, objects: Any) -> None:
    attempts: set[UUID] = session.info.setdefault(_ATTEMPTS, set())
    exams: set[UUID] = session.info.setdefault(_EXAMS, set())
    for obj in objects:
        if isinstance(obj, AttemptModel):
            attempts.add(obj.id)
        elif isinstance(obj, ExamViolation):
            attempts.add(obj.attempt_id)
        elif isinstance(obj, ExamModel):
            exams.add(obj.id)
        elif isinstance(obj, (ExamItem, ExamSection)):
            exams.add(obj.exam_id)


def _after_flush(session: Session, _ctx: Any) -> None:
    _collect(session, list(session.new) + list(session.dirty) + list(session.deleted))


def _on_execute(state: ORMExecuteState) -> None:
    stmt = state.statement
    if isinstance(stmt, (Update, Delete)) and getattr(stmt.table, "name", None) in BULK_TABLES:
        state.session.info[_ALL] = True


def clear(attempts: set[UUID], exams: set[UUID], everything: bool) -> None:
    """Drop the cached copies (safe to call with nothing to do)."""
    if sync_redis is None or not settings.LIVE_EXAM_REDIS or not (attempts or exams or everything):
        return
    try:
        pipe = sync_redis.pipeline(transaction=False)
        for attempt_id in attempts:
            pipe.incr(keys.attempt_version(attempt_id))
            pipe.expire(keys.attempt_version(attempt_id), 7 * 86400)
        if attempts:
            pipe.delete(*(keys.meta(a) for a in attempts))
        for exam_id in exams:
            pipe.incr(keys.exam_epoch(exam_id))
            pipe.expire(keys.exam_epoch(exam_id), 30 * 86400)
        if everything:
            pipe.incr(keys.GLOBAL_EPOCH)
        pipe.execute()
    except Exception:
        log.warning("Couldn't clear cached exam state (it expires on its own)", exc_info=True)


def _after_commit(session: Session) -> None:
    attempts: set[UUID] = session.info.pop(_ATTEMPTS, set())
    exams: set[UUID] = session.info.pop(_EXAMS, set())
    everything: bool = bool(session.info.pop(_ALL, False))
    clear(attempts, exams, everything)


def _after_rollback(session: Session) -> None:
    for key in (_ATTEMPTS, _EXAMS, _ALL):
        session.info.pop(key, None)


def install() -> None:
    """Hook the events once (idempotent)."""
    if not event.contains(Session, "after_flush", _after_flush):
        event.listen(Session, "after_flush", _after_flush)
        event.listen(Session, "do_orm_execute", _on_execute)
        event.listen(Session, "after_commit", _after_commit)
        event.listen(Session, "after_soft_rollback", lambda s, _tx: _after_rollback(s))
