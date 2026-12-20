"""
Candidates sitting one exam, as the exam page behaves.

Each simulated candidate takes one seeded assignment (students.csv), starts the
attempt, loads the questions, answers them at a human pace, keeps the page's
background requests going, and submits. Two client behaviours:

  LOADTEST_CLIENT=current   the exam page before batching: one save per answer
                            change, a heartbeat save every 30s, status every 20s,
                            the attempt reloaded every 90s.
  LOADTEST_CLIENT=batched   the new page: changed answers sent together every 10s,
                            all answers every 5 minutes, status every 60s.

Settings (environment):
  LOADTEST_JWT_SECRET     staging's JWT_SECRET (tokens are signed here; never production)
  LOADTEST_JWT_ALGORITHM  default HS256
  LOADTEST_STUDENTS       CSV from loadtest.seed (default students.csv)
  LOADTEST_ANSWER_SECONDS "20-60": seconds spent per question
  LOADTEST_ANSWER_COUNT   questions to answer (default: all)

Run (the host is the cbt service, without /api/v1):
  uv run --with locust==2.32.4 locust -f loadtest/locustfile.py --host https://cbt-staging.example \\
      --users 5000 --spawn-rate 100
"""
import csv
import os
import random
import time
from collections.abc import Iterator
from threading import Lock
from typing import Any
from uuid import uuid4

from locust import FastHttpUser, events, task  # first: patches the network libraries
from locust.exception import StopUser

import gevent
import jwt

V1 = "/api/v1"
CLIENT: str = os.environ.get("LOADTEST_CLIENT", "current")
PROXY_SECRET: str = os.environ.get("LOADTEST_PROXY_SECRET", "")
SECRET: str = os.environ.get("LOADTEST_JWT_SECRET", "")
ALGORITHM: str = os.environ.get("LOADTEST_JWT_ALGORITHM", "HS256")
_lo, _, _hi = os.environ.get("LOADTEST_ANSWER_SECONDS", "20-60").partition("-")
ANSWER_SECONDS: tuple[float, float] = (float(_lo), float(_hi or _lo))
ANSWER_COUNT: int | None = int(os.environ["LOADTEST_ANSWER_COUNT"]) if os.environ.get("LOADTEST_ANSWER_COUNT") else None

# How often the page sends each background request, by client.
STATUS_EVERY: float = 20 if CLIENT == "current" else 60
HEARTBEAT_EVERY: float | None = 30 if CLIENT == "current" else None
RELOAD_EVERY: float | None = 90 if CLIENT == "current" else None
BATCH_EVERY: float = 10
SNAPSHOT_EVERY: float = 300

_rows_lock = Lock()
_rows: Iterator[dict[str, str]] | None = None


def _next_candidate() -> dict[str, str]:
    global _rows
    with _rows_lock:
        if _rows is None:
            with open(os.environ.get("LOADTEST_STUDENTS", "students.csv")) as f:
                rows = list(csv.DictReader(f))
            if not rows:
                raise RuntimeError("students.csv is empty: run loadtest.seed first.")
            _rows = iter(rows)
        try:
            return next(_rows)
        except StopIteration:
            raise StopUser()


@events.test_start.add_listener
def _check(environment: Any, **_: Any) -> None:
    if not SECRET:
        raise RuntimeError("Set LOADTEST_JWT_SECRET to staging's JWT_SECRET.")
    if CLIENT not in ("current", "batched"):
        raise RuntimeError("LOADTEST_CLIENT must be 'current' or 'batched'.")


def _token(student_id: str, org_id: str) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": student_id, "org_id": org_id, "role": "student", "verified": True, "type": "access",
        "jti": str(uuid4()), "iat": now, "exp": now + 6 * 3600,
    }
    return jwt.encode(payload, SECRET, algorithm=ALGORITHM)


def _answer_for(item: dict[str, Any]) -> list[str]:
    options: list[dict[str, Any]] = item.get("options") or []
    if options:
        return [str(random.choice(options)["key"])]
    return [f"Load test answer {random.randint(1, 10_000)}"]


class Candidate(FastHttpUser):
    """One candidate: start → load questions → answer and keep the page alive → submit."""

    def on_start(self) -> None:
        row = _next_candidate()
        # Content-Type stated outright (Locust adds it for json= too), so every
        # request carries exactly one.
        self.headers: dict[str, str] = {
            "Authorization": f"Bearer {_token(row['student_id'], row['org_id'])}",
            "Content-Type": "application/json",
        }
        if PROXY_SECRET:  # staging runs with PROXY_SHARED_SECRET set
            self.headers["X-Juwazi-Proxy"] = PROXY_SECRET
        self.exam_id: str = row["exam_id"]
        self.assignment_id: str = row["assignment_id"]
        self.attempt_id: str | None = None
        self.items: list[dict[str, Any]] = []
        self.answers: dict[str, dict[str, Any]] = {}
        self.changed: set[str] = set()

    # ------------------------------------------------------------ requests

    def _start(self) -> None:
        while True:
            with self.client.post(
                f"{V1}/attempts", json={"exam_id": self.exam_id, "assignment_id": self.assignment_id},
                headers=self.headers, name="start attempt", catch_response=True,
            ) as r:
                if r.status_code == 429:          # waiting room: try again when told
                    r.success()
                    wait = float(r.headers.get("Retry-After", "5"))
                    gevent.sleep(wait + random.uniform(0, 2))
                    continue
                if r.status_code != 200:
                    r.failure(f"{r.status_code}: {(r.text or r.error or '')!s:.200}")
                    raise StopUser()
                self.attempt_id = r.json()["id"]
                return

    def _load_questions(self) -> None:
        r = self.client.get(f"{V1}/attempts/{self.attempt_id}/exam", headers=self.headers, name="load questions")
        if r.status_code != 200:
            raise StopUser()
        self.items = [i for s in r.json()["sections"] for i in s["items"]]
        self.client.get(f"{V1}/attempts/{self.attempt_id}/responses", headers=self.headers, name="load saved answers")

    def _payload(self, item_id: str) -> dict[str, Any]:
        return self.answers[item_id]

    def _save_one(self, item_id: str, name: str = "save answer") -> None:
        self.client.post(
            f"{V1}/attempts/{self.attempt_id}/responses", json=self._payload(item_id),
            headers=self.headers, name=name,
        )

    def _save_batch(self, item_ids: list[str], name: str = "save answers (batch)") -> None:
        if not item_ids:
            return
        self.client.post(
            f"{V1}/attempts/{self.attempt_id}/responses/batch",
            json={"answers": [self._payload(i) for i in item_ids]}, headers=self.headers, name=name,
        )

    def _status(self) -> bool:
        """False once the attempt is closed."""
        r = self.client.get(f"{V1}/attempts/{self.attempt_id}/status", headers=self.headers, name="status")
        try:
            return r.status_code != 200 or r.json().get("status") == "started"
        except Exception:
            return True

    # ------------------------------------------------------------ the exam

    @task
    def sit_exam(self) -> None:
        self._start()
        self._load_questions()
        todo = self.items[:ANSWER_COUNT] if ANSWER_COUNT else list(self.items)
        random.shuffle(todo)
        now = time.monotonic()
        due: dict[str, float] = {
            "answer": now + random.uniform(*ANSWER_SECONDS),
            "status": now + random.uniform(0, STATUS_EVERY),
            "batch": now + BATCH_EVERY,
            "snapshot": now + SNAPSHOT_EVERY,
        }
        if HEARTBEAT_EVERY:
            due["heartbeat"] = now + HEARTBEAT_EVERY
        if RELOAD_EVERY:
            due["reload"] = now + RELOAD_EVERY
        current_item: str | None = None
        open_ = True
        while open_:
            what, at = min(due.items(), key=lambda kv: kv[1])
            gevent.sleep(max(0.0, at - time.monotonic()))
            if what == "answer":
                if not todo:
                    break
                item = todo.pop()
                current_item = str(item["id"])
                self.answers[current_item] = {
                    "item_id": current_item, "exam_item_id": item["exam_item_id"], "answer": _answer_for(item),
                    "time_spent_seconds": int(random.uniform(*ANSWER_SECONDS)), "is_flagged": False,
                }
                if CLIENT == "current":
                    self._save_one(current_item)
                else:
                    self.changed.add(current_item)
                due["answer"] = time.monotonic() + random.uniform(*ANSWER_SECONDS)
            elif what == "status":
                open_ = self._status()
                due["status"] = time.monotonic() + STATUS_EVERY
            elif what == "heartbeat":
                if current_item:
                    self._save_one(current_item, name="heartbeat save")
                due["heartbeat"] = time.monotonic() + (HEARTBEAT_EVERY or 30)
            elif what == "reload":
                self.client.get(f"{V1}/attempts/{self.attempt_id}", headers=self.headers, name="reload attempt")
                due["reload"] = time.monotonic() + (RELOAD_EVERY or 90)
            elif what == "batch":
                if CLIENT == "batched":
                    self._save_batch(sorted(self.changed))
                    self.changed.clear()
                due["batch"] = time.monotonic() + BATCH_EVERY
            elif what == "snapshot":
                if CLIENT == "batched":
                    self._save_batch(sorted(self.answers), name="save all answers (snapshot)")
                due["snapshot"] = time.monotonic() + SNAPSHOT_EVERY
        # Finished (or time ran out): send what's left, then submit, as the page does.
        if CLIENT == "batched":
            self._save_batch(sorted(self.answers), name="save all answers (before submit)")
        if open_:
            self.client.post(f"{V1}/attempts/{self.attempt_id}/submit", headers=self.headers, name="submit")
        raise StopUser()
