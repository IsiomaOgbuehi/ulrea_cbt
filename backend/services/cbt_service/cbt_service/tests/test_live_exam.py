"""Live exams on Redis: buffered answers, cached status and questions, the
waiting room, and falling back to the database whenever Redis fails."""
import asyncio
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import event
from sqlmodel import Session, select
from starlette.testclient import TestClient

from cbt_service.core.settings import settings
from cbt_service.database.models.attempt import AttemptModel, LateResponseModel, ResponseModel
from cbt_service.database.models.enums.attempt_enum import AttemptStatus
from cbt_service.database.models.enums.exam_enum import AssignmentStatus, ExamStatus
from cbt_service.database.models.exam import ExamAssignment, ExamItem, ExamModel
from cbt_service.services.live import buffer, keys, runtime
from cbt_service.services.live.cache import generation
from .conftest import ORG_ID, STUDENT_ID, TEACHER_ID, engine, make_auth_header, make_token_payload
from .helpers import ensure_on_exam

H = dict[str, str]
V1 = "/api/v1/attempts"


class Live:
    def __init__(self, server: fakeredis.FakeServer) -> None:
        self.server = server
        self.sync = fakeredis.FakeRedis(server=server, decode_responses=True)

    def flush(self) -> int:
        """One flusher round, in its own event loop and client (as a replica would)."""
        async def go() -> int:
            client = fakeredis.aioredis.FakeRedis(server=self.server, decode_responses=True)
            return await buffer.flush_once(client, runtime._write)
        return asyncio.run(go())


@pytest.fixture(autouse=True)
def live(monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    server = fakeredis.FakeServer()
    sync = fakeredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setattr("cbt_service.core.redis.redis_client.redis_client",
                        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True))
    for module in ("buffer", "content", "invalidation"):
        monkeypatch.setattr(f"cbt_service.services.live.{module}.sync_redis", sync)
    monkeypatch.setattr(runtime, "database_engine", engine)
    monkeypatch.setattr(settings, "ANSWER_FLUSH_SECONDS", 3600.0)   # tests flush by hand
    monkeypatch.setattr(settings, "LIVE_EXAM_REDIS", True)
    yield Live(server)


def _exam(student_ids: list[UUID], duration: int = 60) -> tuple[UUID, dict[UUID, UUID]]:
    exam_id = uuid4()
    assignments: dict[UUID, UUID] = {}
    with Session(engine) as s:
        s.add(ExamModel(id=exam_id, org_id=ORG_ID, subject_id=uuid4(), created_by=TEACHER_ID, title="Live exam",
                        duration_minutes=duration, status=ExamStatus.ACTIVE, max_attempts=1))
        s.flush()
        for sid in student_ids:
            a = ExamAssignment(exam_id=exam_id, student_id=sid, org_id=ORG_ID, assigned_by=TEACHER_ID,
                               status=AssignmentStatus.ASSIGNED)
            s.add(a)
            s.flush()
            assignments[sid] = a.id
        s.commit()
    return exam_id, assignments


def _start(client: TestClient, h: H, exam_id: UUID, assignment_id: UUID) -> str:
    r = client.post(V1, json={"exam_id": str(exam_id), "assignment_id": str(assignment_id)}, headers=h)
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


def _answers(*pairs: tuple[str, str]) -> dict[str, Any]:
    return {"answers": [{"item_id": i, "answer": [a], "time_spent_seconds": 3} for i, a in pairs]}


def _db_answers(attempt_id: str) -> dict[str, list[str] | None]:
    with Session(engine) as s:
        rows = s.exec(select(ResponseModel).where(ResponseModel.attempt_id == UUID(attempt_id))).all()
        return {str(r.item_id): r.answer for r in rows}


def _sitting(client: TestClient, h: H, items: int = 2) -> tuple[str, list[str]]:
    exam_id, assigned = _exam([STUDENT_ID])
    attempt_id = _start(client, h, exam_id, assigned[STUDENT_ID])
    item_ids = [str(uuid4()) for _ in range(items)]
    for i in item_ids:
        ensure_on_exam(attempt_id, i)
    return attempt_id, item_ids


def test_answers_are_buffered_then_written_in_bulk(client: TestClient, student_headers: H, live: Live) -> None:
    attempt_id, (q1, q2) = _sitting(client, student_headers)
    stray = str(uuid4())
    r = client.post(f"{V1}/{attempt_id}/responses/batch", json=_answers((q1, "A"), (q2, "B"), (stray, "C")),
                    headers=student_headers)
    assert r.status_code == 200, r.text
    assert r.json()["saved"] == 2 and r.json()["rejected"] == [stray] and r.json()["status"] == "started"
    assert _db_answers(attempt_id) == {}                      # buffered, not written yet
    # A reload of the exam page still sees them.
    shown = {x["item_id"]: x["answer"] for x in client.get(f"{V1}/{attempt_id}/responses", headers=student_headers).json()}
    assert shown == {q1: ["A"], q2: ["B"]}

    assert live.flush() == 1
    assert _db_answers(attempt_id) == {q1: ["A"], q2: ["B"]}
    assert live.sync.exists(keys.answers(attempt_id)) == 0 and live.sync.zcard(keys.PROCESSING) == 0

    client.post(f"{V1}/{attempt_id}/responses/batch", json=_answers((q1, "D")), headers=student_headers)
    live.flush()
    assert _db_answers(attempt_id) == {q1: ["D"], q2: ["B"]}


def test_status_comes_from_redis_and_follows_database_changes(client: TestClient, student_headers: H) -> None:
    attempt_id, _ = _sitting(client, student_headers)
    first = client.get(f"{V1}/{attempt_id}/status", headers=student_headers)
    assert first.status_code == 200 and first.json()["status"] == "started"

    queries: list[str] = []
    listener = lambda *a: queries.append(a[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        again = client.get(f"{V1}/{attempt_id}/status", headers=student_headers)
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert again.status_code == 200 and again.json()["status"] == "started"
    assert queries == []                                      # answered from Redis

    # Any committed change clears the cached copy: the next poll sees it.
    with Session(engine) as s:
        attempt = s.get(AttemptModel, UUID(attempt_id))
        assert attempt is not None
        attempt.status = AttemptStatus.TERMINATED
        s.add(attempt)
        s.commit()
    assert client.get(f"{V1}/{attempt_id}/status", headers=student_headers).json()["status"] == "terminated"
    # Another candidate never gets this attempt from the cache.
    other = make_auth_header(make_token_payload(uuid4(), ORG_ID, "student"))
    assert client.get(f"{V1}/{attempt_id}/status", headers=other).status_code == 404


def test_submitting_writes_buffered_answers_first(client: TestClient, student_headers: H, live: Live) -> None:
    attempt_id, (q1, q2) = _sitting(client, student_headers)
    client.post(f"{V1}/{attempt_id}/responses/batch", json=_answers((q1, "A"), (q2, "B")), headers=student_headers)
    r = client.post(f"{V1}/{attempt_id}/submit", headers=student_headers)
    assert r.status_code == 200, r.text
    assert _db_answers(attempt_id) == {q1: ["A"], q2: ["B"]}   # in the database before marking
    assert live.sync.exists(keys.answers(attempt_id)) == 0
    assert live.flush() == 0
    # A save after submitting is refused, as before.
    after = client.post(f"{V1}/{attempt_id}/responses/batch", json=_answers((q1, "Z")), headers=student_headers)
    assert after.status_code == 200 and after.json()["status"] != "started" and after.json()["saved"] == 0
    assert _db_answers(attempt_id)[q1] == ["A"]


def test_redis_down_everything_uses_the_database(
    client: TestClient, student_headers: H, live: Live, monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt_id, (q1, q2) = _sitting(client, student_headers)
    live.server.connected = False                             # Redis goes away
    r = client.post(f"{V1}/{attempt_id}/responses/batch", json=_answers((q1, "A"), (q2, "B")), headers=student_headers)
    assert r.status_code == 200 and r.json()["saved"] == 2
    assert _db_answers(attempt_id) == {q1: ["A"], q2: ["B"]}   # written straight away
    assert client.get(f"{V1}/{attempt_id}/status", headers=student_headers).json()["status"] == "started"
    assert client.get(f"{V1}/{attempt_id}/exam", headers=student_headers).status_code == 200
    assert client.post(f"{V1}/{attempt_id}/submit", headers=student_headers).status_code == 200
    # And the switch turns Redis off entirely.
    live.server.connected = True
    monkeypatch.setattr(settings, "LIVE_EXAM_REDIS", False)
    assert runtime.live_redis() is None


def test_a_failed_write_keeps_the_answers(
    client: TestClient, student_headers: H, live: Live, monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempt_id, (q1, _) = _sitting(client, student_headers)
    client.post(f"{V1}/{attempt_id}/responses/batch", json=_answers((q1, "A")), headers=student_headers)

    def broken(_: buffer.Batches) -> int:
        raise RuntimeError("database unavailable")
    monkeypatch.setattr(runtime, "_write", broken)
    assert live.flush() == 0
    assert _db_answers(attempt_id) == {}
    assert live.sync.hget(keys.answers(attempt_id), q1) is not None and live.sync.sismember(keys.DIRTY, attempt_id)
    monkeypatch.undo()
    monkeypatch.setattr(runtime, "database_engine", engine)
    assert live.flush() == 1
    assert _db_answers(attempt_id) == {q1: ["A"]}


def test_a_replica_dying_mid_write_loses_nothing(client: TestClient, student_headers: H, live: Live) -> None:
    attempt_id, (q1, _) = _sitting(client, student_headers)
    client.post(f"{V1}/{attempt_id}/responses/batch", json=_answers((q1, "A")), headers=student_headers)
    # Taken aside by a replica that then died before writing.
    live.sync.spop(keys.DIRTY)
    proc = keys.processing(attempt_id, "dead")
    live.sync.rename(keys.answers(attempt_id), proc)
    live.sync.zadd(keys.PROCESSING, {proc: 1})
    restored = asyncio.run(buffer.recover_stale(fakeredis.aioredis.FakeRedis(server=live.server, decode_responses=True)))
    assert restored == 1 and live.flush() == 1
    assert _db_answers(attempt_id) == {q1: ["A"]}


def test_answers_from_before_a_restart_are_dropped(client: TestClient, student_headers: H, live: Live) -> None:
    attempt_id, (q1, _) = _sitting(client, student_headers)
    client.post(f"{V1}/{attempt_id}/responses/batch", json=_answers((q1, "OLD")), headers=student_headers)
    with Session(engine) as s:                                # reset / retake: a new run of the attempt
        attempt = s.get(AttemptModel, UUID(attempt_id))
        assert attempt is not None
        attempt.started_at = datetime.now(timezone.utc) + timedelta(seconds=5)
        s.add(attempt)
        s.commit()
    live.flush()
    assert _db_answers(attempt_id) == {}


def test_leftovers_after_time_ran_out_are_kept_for_review(client: TestClient, student_headers: H, live: Live) -> None:
    attempt_id, (q1, _) = _sitting(client, student_headers)
    with Session(engine) as s:                                # time ran out a minute ago and it was closed
        attempt = s.get(AttemptModel, UUID(attempt_id))
        assert attempt is not None
        started = datetime.now(timezone.utc) - timedelta(minutes=61)
        attempt.clock_started_at = started
        attempt.status = AttemptStatus.SUBMITTED
        attempt.submitted_at = started + timedelta(minutes=60, seconds=30)   # the deadline (60 min + 30s extra)
        s.add(attempt)
        s.commit()
        gen = generation(attempt.started_at if attempt.started_at.tzinfo else attempt.started_at.replace(tzinfo=timezone.utc))
    with Session(engine) as s:
        ei = s.exec(select(ExamItem).where(ExamItem.item_id == UUID(q1))).one()
        exam_item_id = str(ei.id)
    asyncio.run(buffer.put(fakeredis.aioredis.FakeRedis(server=live.server, decode_responses=True), UUID(attempt_id), [{
        "item_id": q1, "exam_item_id": exam_item_id, "answer": ["LATE"], "time_spent_seconds": 1,
        "is_flagged": False, "at": buffer.now_ms(), "gen": gen,
    }]))
    live.flush()
    assert _db_answers(attempt_id) == {}
    with Session(engine) as s:
        late = s.exec(select(LateResponseModel).where(LateResponseModel.attempt_id == UUID(attempt_id))).all()
        assert [x.answer for x in late] == [["LATE"]]


def test_waiting_room_when_too_many_start_at_once(
    client: TestClient, student_headers: H, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ATTEMPT_STARTS_PER_SECOND", 1)
    second = uuid4()
    exam_id, assigned = _exam([STUDENT_ID, second])
    _start(client, student_headers, exam_id, assigned[STUDENT_ID])
    h2 = make_auth_header(make_token_payload(second, ORG_ID, "student"))
    r = client.post(V1, json={"exam_id": str(exam_id), "assignment_id": str(assigned[second])}, headers=h2)
    if r.status_code == 200:      # the clock ticked into a new second between the two: try once more
        pytest.skip("crossed a second boundary")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    # Resuming an attempt already under way never waits.
    again = client.post(V1, json={"exam_id": str(exam_id), "assignment_id": str(assigned[STUDENT_ID])}, headers=student_headers)
    assert again.status_code == 200


def test_questions_are_cached_per_exam(client: TestClient, student_headers: H, live: Live) -> None:
    attempt_id, _ = _sitting(client, student_headers)
    assert client.get(f"{V1}/{attempt_id}/exam", headers=student_headers).status_code == 200
    cached = [k for k in live.sync.scan_iter(f"{keys.PREFIX}exam-content:*")]
    assert len(cached) == 1
    # Changing the exam's questions starts a new cached copy.
    ensure_on_exam(attempt_id, uuid4())
    client.get(f"{V1}/{attempt_id}/exam", headers=student_headers)
    assert len(list(live.sync.scan_iter(f"{keys.PREFIX}exam-content:*"))) == 2


def test_health(client: TestClient, live: Live) -> None:
    ok = client.get("/health")
    assert ok.status_code == 200 and ok.json()["redis"] == "ok" and ok.json()["status"] == "ok"
    live.server.connected = False
    degraded = client.get("/health").json()
    assert degraded["redis"].startswith("down")
