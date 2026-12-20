"""
Seed (or remove) load-test candidates for one exam on STAGING.

Creates N synthetic candidates as assignments on an existing exam, so a load
test can start, answer and submit it. The candidates don't exist in the auth
service: the load test signs its own tokens with the staging JWT secret.
Everything seeded is marked with LOADTEST_ACTOR, so --cleanup removes exactly
what this script created (and the attempts, answers and violations they made).

    DATABASE_URL=postgresql://...staging... \\
    uv run python -m loadtest.seed --exam-id <uuid> --students 5000 --out students.csv --yes
    uv run python -m loadtest.seed --exam-id <uuid> --cleanup --yes
"""
import argparse
import csv
import sys
import time
from urllib.parse import urlparse
from uuid import UUID, uuid4

from sqlalchemy import Engine, text
from sqlmodel import Session, col, create_engine, delete, select

from cbt_service.database.models.attempt import AttemptModel, LateResponseModel, ResponseModel
from cbt_service.database.models.exam import ExamAssignment, ExamModel
from cbt_service.database.models.violation import ExamViolation
from cbt_service.database.postgres_database import DATABASE_URL

# Marks every row this script creates; never a real person's id.
LOADTEST_ACTOR: UUID = UUID("10ad7e57-0000-4000-8000-000000000000")
BATCH: int = 1000
CONNECT_TIMEOUT_SECONDS: int = 15


def _host() -> str:
    return urlparse(DATABASE_URL).hostname or "?"


def _engine() -> Engine:
    """Its own engine: gives up on a database it can't reach instead of waiting
    without a word, and sends each batch of rows in a few round trips."""
    return create_engine(
        DATABASE_URL, connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
        executemany_mode="values_plus_batch", pool_pre_ping=True,
    )


def _check_connection(engine: Engine) -> None:
    print(f"Connecting (gives up after {CONNECT_TIMEOUT_SECONDS}s)...", flush=True)
    started = time.monotonic()
    try:
        with engine.connect() as conn:
            conn.execute(text("select 1"))
    except Exception as exc:
        sys.exit(
            f"Couldn't reach the database: {exc}\n"
            "On Supabase, use the pooler connection string (Project Settings > Database > "
            "Connection string > Session pooler): the direct db.<ref>.supabase.co host needs IPv6."
        )
    print(f"Connected in {time.monotonic() - started:.1f}s.", flush=True)


def seed(exam_id: UUID, students: int, out: str) -> None:
    engine = _engine()
    _check_connection(engine)
    # expire_on_commit=False: the ids are known before saving, so nothing is read back afterwards.
    with Session(engine, expire_on_commit=False) as session:
        exam: ExamModel | None = session.get(ExamModel, exam_id)
        if exam is None:
            sys.exit(f"No exam {exam_id} in this database.")
        org_id: UUID = exam.org_id
        title: str = exam.title
        rows: list[tuple[UUID, UUID]] = []
        for start in range(0, students, BATCH):
            chunk = [
                ExamAssignment(exam_id=exam_id, student_id=uuid4(), org_id=org_id, assigned_by=LOADTEST_ACTOR)
                for _ in range(min(BATCH, students - start))
            ]
            pairs: list[tuple[UUID, UUID]] = [(a.student_id, a.id) for a in chunk]
            session.add_all(chunk)
            session.commit()
            rows.extend(pairs)
            print(f"  {len(rows)}/{students} assigned", flush=True)
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["student_id", "assignment_id", "exam_id", "org_id"])
        for sid, aid in rows:
            w.writerow([sid, aid, exam_id, org_id])
    print(f"Wrote {out}: {len(rows)} candidates for exam {title!r}.")


def cleanup(exam_id: UUID) -> None:
    engine = _engine()
    _check_connection(engine)
    with Session(engine) as session:
        students: list[UUID] = list(session.exec(
            select(ExamAssignment.student_id).where(
                ExamAssignment.exam_id == exam_id, ExamAssignment.assigned_by == LOADTEST_ACTOR,
            )
        ).all())
        if not students:
            print("Nothing to remove.")
            return
        removed: dict[str, int] = {"answers": 0, "attempts": 0, "assignments": 0}
        for start in range(0, len(students), BATCH):
            chunk = students[start:start + BATCH]
            attempts = select(AttemptModel.id).where(
                AttemptModel.exam_id == exam_id, col(AttemptModel.student_id).in_(chunk),
            )
            for model in (ResponseModel, LateResponseModel, ExamViolation):
                result = session.exec(delete(model).where(col(model.attempt_id).in_(attempts)))  # type: ignore[attr-defined]
                if model is ResponseModel:
                    removed["answers"] += result.rowcount
            removed["attempts"] += session.exec(delete(AttemptModel).where(
                AttemptModel.exam_id == exam_id, col(AttemptModel.student_id).in_(chunk),
            )).rowcount
            removed["assignments"] += session.exec(delete(ExamAssignment).where(
                ExamAssignment.exam_id == exam_id, ExamAssignment.assigned_by == LOADTEST_ACTOR,
                col(ExamAssignment.student_id).in_(chunk),
            )).rowcount
            session.commit()
        print(f"Removed {removed}.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--exam-id", type=UUID, required=True)
    p.add_argument("--students", type=int, default=1000)
    p.add_argument("--out", default="students.csv")
    p.add_argument("--cleanup", action="store_true", help="remove what this script seeded for the exam")
    p.add_argument("--yes", action="store_true", help="confirm the database host shown is staging")
    a = p.parse_args()
    print(f"Database host: {_host()}", flush=True)
    if not a.yes:
        sys.exit("Check that host is STAGING, then run again with --yes.")
    if a.cleanup:
        cleanup(a.exam_id)
    else:
        seed(a.exam_id, a.students, a.out)


if __name__ == "__main__":
    main()
