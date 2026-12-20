import asyncio
from dataclasses import dataclass, field
from uuid import UUID, uuid4
from datetime import datetime, timezone, timedelta
from fastapi import HTTPException
from sqlmodel import Session, delete, select, col, delete, func, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy import and_, or_

from pydantic import BaseModel
from typing import Any
import math
import re
import random
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from io import BytesIO
from fastapi.responses import StreamingResponse


from cbt_service.database.models.violation import ExamViolation
from cbt_service.database.models.enums.exam_enum import AssignmentStatus, ExamAction, ExamStatus
from cbt_service.schemas.item_subject_schemas import ItemForDisplayRead, ItemForScoringRead
from cbt_service.services.item.item_service import ItemService
from cbt_service.database.models.exam import ExamAssignment, ExamItem, ExamModel, PracticeSummary
from cbt_service.database.models.item import ItemModel
from cbt_service.services.marking.scoring import pass_threshold, score_answer, verdict
from cbt_service.services.exam_service import ExamService, _log
from cbt_service.services.paging import page_of, total_pages
from sqlmodel.sql.expression import SelectOfScalar
from cbt_service.database.models.attempt import AttemptModel, LateResponseModel, ResponseModel
from cbt_service.services.live import buffer as answer_buffer
from cbt_service.services.live import content as live_content
from cbt_service.services.live.cache import LiveAttempt, build as build_live, generation

from cbt_service.schemas.attempt_schemas import (
    AttemptDetailRead,
    AttemptExamRead,
    AttemptItemRead,
    AttemptResponseDetail,
    AttemptSectionRead,
    CohortAttemptSummary,
    ExtraTimePreview,
    ExtraTimeRequest,
    ExtraTimeScope,
    ExtraTimeSkipped,
    ExtraTimeSummary,
    ResetAttemptRequest,
    StartAttemptRequest,
    SaveResponseRequest,
    BatchAnswer,
    BatchSaveResult,
    ManualReviewRequest,
    AttemptRead,
    AttemptStatusRead,
    AttemptReviewRead,
    AttemptOptionRead,
    LateAnswerRead,
    AttemptPage,
    ResponseRead,
    ReviewItem,
    CurrentUser,
)
from cbt_service.database.models.enums.attempt_enum import AttemptStatus
from cbt_service.core.permissions import P


@dataclass
class ExamExportData:
    exam_items: list[Any]
    attempts: list[AttemptModel]
    responses: list[ResponseModel]

# ============================================================
# SERVICE
# ============================================================

# Question types whose options keep their order (shuffling True/False reads oddly).
FIXED_OPTION_TYPES: frozenset[str] = frozenset({"true_false"})
# Time is strict: an attempt closes at its deadline and nothing saved after it
# changes the score. Answers held up by a bad connection that arrive within
# LATE_WINDOW are kept as late answers for staff to accept or reject, with
# evidence (how late, when the last on-time save was).
LATE_WINDOW: timedelta = timedelta(minutes=10)
# The browser's auto-submit at 0:00 can land a moment before the server's
# deadline; such an attempt still counts as closed by time.
CLOCK_SLACK: timedelta = timedelta(seconds=10)

CLOSED_ATTEMPT_STATUSES: tuple[AttemptStatus, ...] = (
    AttemptStatus.SUBMITTED, AttemptStatus.SCORED, AttemptStatus.TERMINATED,
)


_CHUNK: int = 1000   # ids per IN (...) list, far below the driver's parameter cap


def _chunks(ids: list[UUID]) -> list[list[UUID]]:
    return [ids[i:i + _CHUNK] for i in range(0, len(ids), _CHUNK)]


_TAG = re.compile(r"<[^>]*>")


def _answer_key(answer: list[str] | None) -> tuple[str, ...]:
    """An answer reduced for comparing: no markup or spacing, order ignored, blanks dropped."""
    parts: list[str] = []
    for value in answer or []:
        text: str = " ".join(_TAG.sub(" ", str(value)).replace("&nbsp;", " ").split())
        if text:
            parts.append(text)
    return tuple(sorted(parts))


def _late_changes_nothing(late: list[str] | None, saved: list[str] | None) -> bool:
    """
    A save that arrived after time ran out but carries no real answer: blank
    (the 30-second timing save on an unanswered question) or the answer that
    was already saved on time. Nothing for staff to decide.
    """
    key: tuple[str, ...] = _answer_key(late)
    return not key or key == _answer_key(saved)


@dataclass
class _ExtraTimePlan:
    running: list[UUID] = field(default_factory=list)     # extra_seconds += minutes
    waiting: list[UUID] = field(default_factory=list)     # reopened earlier: resume_seconds += minutes
    reopen: list[UUID] = field(default_factory=list)      # ran out of time: reopen
    reopen_assignments: list[UUID] = field(default_factory=list)
    skipped: list[ExtraTimeSkipped] = field(default_factory=list)
    exam_ids: set[UUID] = field(default_factory=set)


def _record_practice(session: Session, attempt: AttemptModel) -> None:
    """A practice attempt was submitted: update the student's progress on it."""
    summary = session.exec(
        select(PracticeSummary).where(
            PracticeSummary.exam_id == attempt.exam_id, PracticeSummary.student_id == attempt.student_id,
        )
    ).first() or PracticeSummary(exam_id=attempt.exam_id, student_id=attempt.student_id, org_id=attempt.org_id)
    summary.times_taken += 1
    summary.last_percentage = attempt.percentage
    if attempt.percentage is not None:
        summary.best_percentage = max(summary.best_percentage or 0.0, attempt.percentage)
    summary.last_taken_at = attempt.submitted_at
    session.add(summary)


class AttemptService:

    @staticmethod
    def _set_assignment_status(session: Session, attempt: AttemptModel, status: AssignmentStatus) -> None:
        """Keep the assignment's status in step with the attempt (counts and lists use it)."""
        assignment: ExamAssignment | None = (
            session.get(ExamAssignment, attempt.assignment_id) if attempt.assignment_id else None
        )
        if assignment is not None and assignment.status != status:
            assignment.status = status
            session.add(assignment)

    @staticmethod
    def _aware(dt: datetime) -> datetime:
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    @staticmethod
    def has_running_attempt(session: Session, exam_id: UUID, student_id: UUID) -> bool:
        """The student has this exam under way (resuming, not starting anew)."""
        return session.exec(
            select(AttemptModel.id).where(
                AttemptModel.exam_id == exam_id,
                AttemptModel.student_id == student_id,
                AttemptModel.status == AttemptStatus.STARTED,
                col(AttemptModel.practice).is_(False),
            )
        ).first() is not None

    @staticmethod
    def start(session: Session, payload: StartAttemptRequest, student_id: UUID, org_id: UUID) -> AttemptModel:
        exam = session.exec(
            select(ExamModel).where(
                ExamModel.id == payload.exam_id,
                ExamModel.org_id == org_id,
            )
        ).first()
        if not exam:
            raise HTTPException(status_code=404, detail="Exam not found.")

        # assignment = session.exec(
        #     select(ExamAssignment).where(ExamAssignment.id == payload.assignment_id)
        # ).first()
        # Lock the assignment row: two "start" requests arriving together (a
        # double click, two tabs, a retry on a slow connection) wait for each
        # other here, so the second sees the attempt the first created instead
        # of creating a duplicate.
        assignment = session.exec(
            select(ExamAssignment).where(
                ExamAssignment.id == payload.assignment_id,
                ExamAssignment.exam_id == payload.exam_id,
                ExamAssignment.student_id == student_id,
                ExamAssignment.org_id == org_id,
                col(ExamAssignment.practice).is_(False),
            ).with_for_update()
        ).first()
        if not assignment:
            raise HTTPException(status_code=404, detail="Assignment not found.")

        existing = session.exec(
            select(AttemptModel).where(
                AttemptModel.exam_id == payload.exam_id,
                AttemptModel.student_id == student_id,
                col(AttemptModel.practice).is_(False),
            )
        ).all()

        # An attempt already under way carries on whatever the window says: its
        # own deadline (including any extra time given) decides when it ends.
        in_progress = next((a for a in existing if a.status == AttemptStatus.STARTED), None)
        if in_progress:
            return in_progress

        effective_start, effective_end = ExamService.get_effective_window(exam, assignment)
        now = datetime.now(timezone.utc)

        if effective_start and now < effective_start:
            raise HTTPException(status_code=400, detail="This exam is not yet available.")
        if effective_end and now > effective_end:
            raise HTTPException(status_code=400, detail="The window for this exam has closed.")

        # Reactivate a reset attempt in place, instead of creating a new row.
        # A reset is meant to give the SAME attempt a clean restart, not free
        # up a slot for a separate attempt record — otherwise you end up with
        # one permanently-RESET row and a second independent SUBMITTED row.
        reset_attempts = [a for a in existing if a.status == AttemptStatus.RESET]
        if reset_attempts:
            # If more than one has ever been reset, resume the most recent.
            attempt_to_resume = max(reset_attempts, key=lambda a: a.started_at)
            attempt_to_resume.status = AttemptStatus.STARTED
            attempt_to_resume.started_at = datetime.now(timezone.utc)
            attempt_to_resume.clock_started_at = None      # starts when the questions are sent
            attempt_to_resume.extra_seconds = 0
            attempt_to_resume.extra_given_seconds = 0
            attempt_to_resume.resume_seconds = None
            attempt_to_resume.submitted_at = None
            attempt_to_resume.raw_score = None
            attempt_to_resume.final_score = None
            attempt_to_resume.percentage = None
            attempt_to_resume.passed = None
            attempt_to_resume.scored_at = None
            attempt_to_resume.scored_by = None
            session.add(attempt_to_resume)
            AttemptService._set_assignment_status(session, attempt_to_resume, AssignmentStatus.STARTED)
            session.commit()
            session.refresh(attempt_to_resume)
            return attempt_to_resume

        max_attempts = exam.max_attempts or 1
        countable = [a for a in existing if a.status != AttemptStatus.RESET]
        if len(countable) >= max_attempts:
            raise HTTPException(
                status_code=400,
                detail=f"Maximum attempts ({max_attempts}) reached for this exam.",
            )

        attempt = AttemptModel(
            exam_id=payload.exam_id,
            student_id=student_id,
            org_id=org_id,
            assignment_id=payload.assignment_id,
            attempt_number=max((a.attempt_number for a in existing), default=0) + 1,
        )
        session.add(attempt)
        AttemptService._set_assignment_status(session, attempt, AssignmentStatus.STARTED)
        try:
            session.commit()
        except IntegrityError:
            # The database's own guard (one row per attempt number): another
            # request created this attempt a moment ago. Return that one.
            session.rollback()
            same = session.exec(
                select(AttemptModel).where(
                    AttemptModel.exam_id == payload.exam_id,
                    AttemptModel.student_id == student_id,
                    AttemptModel.attempt_number == attempt.attempt_number,
                )
            ).first()
            if same is None:
                raise
            return same
        session.refresh(attempt)
        return attempt


    # @staticmethod
    # def save_response_new(
    #     session: Session, attempt_id: UUID, payload: SaveResponseRequest, student_id: UUID
    # ) -> ResponseModel:
    #     attempt = AttemptService.get_attempt(session, attempt_id, student_id)
    #     if attempt.status != AttemptStatus.STARTED:
    #         raise HTTPException(
    #             status_code=409,
    #             detail={"code": "ATTEMPT_CLOSED", "status": attempt.status.value},
    #         )

    #     now = datetime.now(timezone.utc)
    #     stmt = (
    #         pg_insert(ResponseModel)
    #         .values(
    #             id=uuid4(),  # SQLModel default_factory is NOT applied on Core inserts
    #             attempt_id=attempt_id,
    #             item_id=payload.item_id,
    #             exam_item_id=payload.exam_item_id,
    #             org_id=attempt.org_id,
    #             answer=payload.answer,
    #             time_spent_seconds=payload.time_spent_seconds,
    #             is_flagged=payload.is_flagged,
    #             updated_at=now,
    #         )
    #         .on_conflict_do_update(
    #             index_elements=["attempt_id", "item_id"],
    #             set_={
    #                 "answer": payload.answer,
    #                 "time_spent_seconds": payload.time_spent_seconds,
    #                 "is_flagged": payload.is_flagged,
    #                 "updated_at": now,
    #             },
    #         )
    #         .returning(ResponseModel)
    #     )
    #     response: ResponseModel = session.exec(stmt).scalar_one()
    #     session.commit()
    #     return response

    @staticmethod
    def _allowed(exam: ExamModel) -> timedelta:
        """The candidate's full time: the exam's duration plus its extra time."""
        return timedelta(minutes=exam.duration_minutes, seconds=exam.extra_time_seconds or 0)

    @staticmethod
    def _deadline(attempt: AttemptModel, exam: ExamModel) -> datetime | None:
        """When time runs out; None while the clock is stopped: the questions
        haven't been sent yet, or a reopened attempt is waiting for the
        candidate to come back."""
        if attempt.clock_started_at is None or attempt.resume_seconds is not None:
            return None
        return (
            AttemptService._aware(attempt.clock_started_at) + AttemptService._allowed(exam)
            + timedelta(seconds=attempt.extra_seconds or 0)
        )

    @staticmethod
    def _clock_running(attempt: AttemptModel) -> bool:
        return attempt.clock_started_at is not None and attempt.resume_seconds is None

    @staticmethod
    def _resume_clock(attempt: AttemptModel, exam: ExamModel, now: datetime) -> None:
        """A reopened attempt: the candidate is back, so their time starts now."""
        if attempt.resume_seconds is None or attempt.clock_started_at is None:
            return
        used: timedelta = now - AttemptService._aware(attempt.clock_started_at)
        attempt.extra_seconds = max(
            0, math.ceil((used - AttemptService._allowed(exam)).total_seconds()) + attempt.resume_seconds,
        )
        attempt.resume_seconds = None

    @staticmethod
    def _timing(attempt: AttemptModel, exam: ExamModel | None, now: datetime) -> tuple[datetime, int]:
        """(expires_at, remaining seconds) for the timer. Before the clock starts: the full time."""
        if exam is None:
            return now, 0
        deadline = AttemptService._deadline(attempt, exam)
        stopped_for: timedelta = (
            timedelta(seconds=attempt.resume_seconds) if attempt.resume_seconds is not None
            else AttemptService._allowed(exam) + timedelta(seconds=attempt.extra_seconds or 0)
        )
        expires_at = deadline if deadline is not None else now + stopped_for
        remaining = (
            max(0, int((expires_at - now).total_seconds())) if attempt.status == AttemptStatus.STARTED else 0
        )
        return expires_at, remaining

    @staticmethod
    def save_response(
        session: Session,
        attempt_id: UUID,
        payload: SaveResponseRequest,
        student_id: UUID,
    ) -> ResponseModel | LateResponseModel:
        """
        Save an answer while the attempt is open. After time runs out, an
        answer that arrives within LATE_WINDOW (held up by the connection) is
        kept as a late answer for staff to decide on; it doesn't change the score.
        """
        # One round trip for everything a save needs: the attempt, its exam, the
        # question's entry on the exam (taken from here, not from the client) and
        # any answer already saved. Autosaves are the busiest request in an exam,
        # so each extra query here costs a connection for longer.
        row = session.exec(
            select(AttemptModel, ExamModel, ExamItem, ResponseModel)
            .outerjoin(ExamModel, col(ExamModel.id) == AttemptModel.exam_id)
            .outerjoin(ExamItem, and_(
                col(ExamItem.exam_id) == AttemptModel.exam_id, col(ExamItem.item_id) == payload.item_id,
            ))
            .outerjoin(ResponseModel, and_(
                col(ResponseModel.attempt_id) == AttemptModel.id, col(ResponseModel.item_id) == payload.item_id,
            ))
            .where(AttemptModel.id == attempt_id)
        ).first()
        if row is None or row[0].student_id != student_id:
            raise HTTPException(status_code=404, detail="Attempt not found.")
        attempt: AttemptModel = row[0]
        exam: ExamModel | None = row[1]
        exam_item: ExamItem | None = row[2]
        existing: ResponseModel | None = row[3]
        if exam is None:
            raise HTTPException(status_code=404, detail="Exam not found.")

        now = datetime.now(timezone.utc)
        deadline = AttemptService._deadline(attempt, exam)
        if attempt.status == AttemptStatus.STARTED and deadline is not None and now >= deadline:
            attempt = AttemptService._finalize_submission(session, attempt, exam, auto=True)

        if attempt.status != AttemptStatus.STARTED:
            closed_by_time: bool = (
                deadline is not None
                and attempt.status in (AttemptStatus.SUBMITTED, AttemptStatus.SCORED)
                and attempt.submitted_at is not None
                and AttemptService._aware(attempt.submitted_at) >= deadline - CLOCK_SLACK
            )
            if exam_item is not None and closed_by_time and deadline is not None and now <= deadline + LATE_WINDOW:
                return AttemptService._keep_late_answer(session, attempt, exam_item, payload, now, deadline)
            raise HTTPException(
                status_code=409,
                detail={"code": "ATTEMPT_CLOSED", "status": attempt.status.value},
            )

        if exam_item is None:
            raise HTTPException(status_code=422, detail="This question isn't part of the exam.")

        # Every field is set here (none by the database), so nothing is re-read after saving.
        if existing:
            existing.answer = payload.answer
            existing.time_spent_seconds = payload.time_spent_seconds
            existing.is_flagged = payload.is_flagged
            existing.updated_at = now
            session.add(existing)
            session.commit()
            return existing

        response = ResponseModel(
            attempt_id=attempt_id,
            item_id=payload.item_id,
            exam_item_id=exam_item.id,
            org_id=attempt.org_id,
            answer=payload.answer,
            time_spent_seconds=payload.time_spent_seconds,
            is_flagged=payload.is_flagged,
        )
        session.add(response)
        session.commit()
        return response

    # ------------------------------------------------------------ buffered answers (Redis -> database)

    @staticmethod
    def _responses_by_item(
        session: Session, attempt_ids: list[UUID], item_ids: list[UUID],
    ) -> dict[tuple[UUID, UUID], ResponseModel]:
        if not attempt_ids or not item_ids:
            return {}
        rows = session.exec(
            select(ResponseModel).where(
                col(ResponseModel.attempt_id).in_(attempt_ids), col(ResponseModel.item_id).in_(list(set(item_ids))),
            )
        ).all()
        return {(r.attempt_id, r.item_id): r for r in rows}

    @staticmethod
    def _apply_buffered(
        session: Session, attempt: AttemptModel, entries: list[answer_buffer.Entry],
        existing: dict[tuple[UUID, UUID], ResponseModel],
    ) -> int:
        """Write buffered answers to an open attempt (no commit). Newer answers
        only, and only from this run of the attempt. Returns how many changed."""
        gen: int = generation(AttemptService._aware(attempt.started_at))
        changed = 0
        for e in entries:
            if int(e.get("gen", 0)) != gen:
                continue                          # from before a reset or retake
            item_id, exam_item_id = UUID(str(e["item_id"])), UUID(str(e["exam_item_id"]))
            at: datetime = datetime.fromtimestamp(int(e["at"]) / 1000, tz=timezone.utc)
            row = existing.get((attempt.id, item_id))
            if row is not None:
                if AttemptService._aware(row.updated_at) >= at:
                    continue                      # something newer is already saved
                row.answer, row.time_spent_seconds = e.get("answer"), int(e.get("time_spent_seconds") or 0)
                row.is_flagged, row.updated_at = bool(e.get("is_flagged")), at
            else:
                row = ResponseModel(
                    attempt_id=attempt.id, item_id=item_id, exam_item_id=exam_item_id, org_id=attempt.org_id,
                    answer=e.get("answer"), time_spent_seconds=int(e.get("time_spent_seconds") or 0),
                    is_flagged=bool(e.get("is_flagged")), answered_at=at, updated_at=at,
                )
                existing[(attempt.id, item_id)] = row
            session.add(row)
            changed += 1
        return changed

    @staticmethod
    def write_buffered(session: Session, batches: answer_buffer.Batches) -> int:
        """Write a round of buffered answers for many attempts: one transaction
        for every open attempt. Answers for attempts closed in the meantime are
        kept as late answers when time ran out (as a late save is), else dropped."""
        if not batches:
            return 0
        ids = list(batches)
        rows = session.exec(
            select(AttemptModel, ExamModel)
            .outerjoin(ExamModel, col(ExamModel.id) == AttemptModel.exam_id)
            .where(col(AttemptModel.id).in_(ids))
        ).all()
        found: dict[UUID, tuple[AttemptModel, ExamModel | None]] = {a.id: (a, e) for a, e in rows}
        existing = AttemptService._responses_by_item(
            session, list(found), [UUID(str(e["item_id"])) for es in batches.values() for e in es],
        )
        written = 0
        leftovers: list[tuple[AttemptModel, ExamModel, answer_buffer.Entry]] = []
        for attempt_id, entries in batches.items():
            pair = found.get(attempt_id)
            if pair is None:
                continue                          # attempt deleted
            attempt, exam = pair
            if attempt.status == AttemptStatus.STARTED:
                written += AttemptService._apply_buffered(session, attempt, entries, existing)
            elif exam is not None:
                gen = generation(AttemptService._aware(attempt.started_at))
                leftovers.extend((attempt, exam, e) for e in entries if int(e.get("gen", 0)) == gen)
        session.commit()
        for attempt, exam, e in leftovers:
            deadline = AttemptService._deadline(attempt, exam)
            at = datetime.fromtimestamp(int(e["at"]) / 1000, tz=timezone.utc)
            closed_by_time = (
                deadline is not None and attempt.status in (AttemptStatus.SUBMITTED, AttemptStatus.SCORED)
                and attempt.submitted_at is not None
                and AttemptService._aware(attempt.submitted_at) >= deadline - CLOCK_SLACK
            )
            exam_item = session.get(ExamItem, UUID(str(e["exam_item_id"])))
            if exam_item is None or not closed_by_time or deadline is None or at > deadline + LATE_WINDOW:
                continue
            AttemptService._keep_late_answer(session, attempt, exam_item, SaveResponseRequest(
                item_id=exam_item.item_id, exam_item_id=exam_item.id, answer=e.get("answer"),
                time_spent_seconds=int(e.get("time_spent_seconds") or 0), is_flagged=bool(e.get("is_flagged")),
            ), max(at, deadline), deadline)
        return written

    @staticmethod
    def save_responses_batch(
        session: Session, attempt_id: UUID, student_id: UUID, answers: list[BatchAnswer],
    ) -> BatchSaveResult:
        """Save several answers straight to the database (when Redis isn't used),
        or near/after the deadline, where each answer follows save_response()'s rules."""
        attempt, exam = AttemptService.get_attempt_with_exam(session, attempt_id, student_id)
        if exam is None:
            raise HTTPException(status_code=404, detail="Exam not found.")
        latest: dict[UUID, BatchAnswer] = {a.item_id: a for a in answers}      # last one per question wins
        if attempt.status != AttemptStatus.STARTED:
            return AttemptService._save_one_by_one(session, attempt_id, student_id, list(latest.values()))
        exam_items: dict[UUID, ExamItem] = {
            ei.item_id: ei for ei in session.exec(
                select(ExamItem).where(ExamItem.exam_id == exam.id, col(ExamItem.item_id).in_(list(latest)))
            ).all()
        }
        existing = AttemptService._responses_by_item(session, [attempt.id], list(exam_items))
        now = datetime.now(timezone.utc)
        rejected: list[UUID] = [i for i in latest if i not in exam_items]
        saved = 0
        for item_id, a in latest.items():
            ei = exam_items.get(item_id)
            if ei is None:
                continue
            row = existing.get((attempt.id, item_id)) or ResponseModel(
                attempt_id=attempt.id, item_id=item_id, exam_item_id=ei.id, org_id=attempt.org_id,
                answered_at=now,
            )
            row.answer, row.time_spent_seconds, row.is_flagged, row.updated_at = (
                a.answer, a.time_spent_seconds, a.is_flagged, now,
            )
            session.add(row)
            saved += 1
        session.commit()
        return BatchSaveResult(saved=saved, rejected=rejected, status=attempt.status)

    @staticmethod
    def _save_one_by_one(
        session: Session, attempt_id: UUID, student_id: UUID, answers: list[BatchAnswer],
    ) -> BatchSaveResult:
        """A closed attempt: each answer is kept for review if it's within the late window, else refused."""
        saved = held = 0
        rejected: list[UUID] = []
        status: AttemptStatus = AttemptStatus.SUBMITTED
        for a in answers:
            try:
                result = AttemptService.save_response(session, attempt_id, SaveResponseRequest(
                    item_id=a.item_id, exam_item_id=a.exam_item_id or a.item_id, answer=a.answer,
                    time_spent_seconds=a.time_spent_seconds, is_flagged=a.is_flagged,
                ), student_id)
            except HTTPException as e:
                if e.status_code == 422:
                    rejected.append(a.item_id)
                    continue
                if e.status_code == 409:
                    detail = e.detail if isinstance(e.detail, dict) else {}
                    status = AttemptStatus(str(detail.get("status") or "submitted"))
                    continue
                raise
            if isinstance(result, LateResponseModel):
                held += 1
            else:
                saved += 1
        attempt = session.get(AttemptModel, attempt_id)
        if attempt is not None:
            status = attempt.status
        return BatchSaveResult(saved=saved, held_for_review=held, rejected=rejected, status=status)

    @staticmethod
    def _keep_late_answer(
        session: Session, attempt: AttemptModel, exam_item: ExamItem,
        payload: SaveResponseRequest, now: datetime, deadline: datetime,
    ) -> LateResponseModel:
        """
        One late answer per question: a newer one replaces an undecided older one.
        A save that changes nothing (blank, or the answer saved on time) isn't
        kept, and doesn't replace a real late answer either.
        """
        saved: ResponseModel | None = session.exec(
            select(ResponseModel).where(
                ResponseModel.attempt_id == attempt.id, ResponseModel.item_id == exam_item.item_id,
            )
        ).first()
        if _late_changes_nothing(payload.answer, saved.answer if saved else None):
            session.commit()         # keep the attempt's closing, if this call closed it; nothing else to save
            return LateResponseModel(
                attempt_id=attempt.id, org_id=attempt.org_id,
                item_id=exam_item.item_id, exam_item_id=exam_item.id, answer=payload.answer,
            )
        last_on_time: datetime | None = session.exec(
            select(func.max(ResponseModel.updated_at)).where(
                ResponseModel.attempt_id == attempt.id, col(ResponseModel.updated_at) <= deadline,
            )
        ).one()
        late = session.exec(
            select(LateResponseModel).where(
                LateResponseModel.attempt_id == attempt.id,
                LateResponseModel.item_id == exam_item.item_id,
                LateResponseModel.status == "pending",
            )
        ).first() or LateResponseModel(
            attempt_id=attempt.id, org_id=attempt.org_id,
            item_id=exam_item.item_id, exam_item_id=exam_item.id,
        )
        late.answer = payload.answer
        late.received_at = now
        late.seconds_late = round((now - deadline).total_seconds(), 1)
        late.last_on_time_save_at = last_on_time
        session.add(late)
        session.commit()
        session.refresh(late)
        return late

    @staticmethod
    def late_pending_counts(session: Session, attempt_ids: list[UUID]) -> dict[UUID, int]:
        """Per attempt: late answers waiting for a decision."""
        if not attempt_ids:
            return {}
        rows = session.exec(
            select(LateResponseModel.attempt_id, func.count())
            .where(col(LateResponseModel.attempt_id).in_(attempt_ids), LateResponseModel.status == "pending")
            .group_by(LateResponseModel.attempt_id)
        ).all()
        return {attempt_id: int(n) for attempt_id, n in rows}

    @staticmethod
    def late_answers_for(
        session: Session, attempt: AttemptModel, items: dict[UUID, ItemModel], responses: list[ResponseModel],
    ) -> list[LateAnswerRead]:
        lates = session.exec(
            select(LateResponseModel).where(LateResponseModel.attempt_id == attempt.id)
            .order_by(col(LateResponseModel.received_at))
        ).all()
        if not lates:
            return []
        missing = [l.item_id for l in lates if l.item_id not in items]
        if missing:
            items = {**items, **{i.id: i for i in session.exec(select(ItemModel).where(col(ItemModel.id).in_(missing))).all()}}
        saved: dict[UUID, ResponseModel] = {r.item_id: r for r in responses}
        out: list[LateAnswerRead] = []
        for l in lates:
            item = items.get(l.item_id)
            current = saved.get(l.item_id)
            out.append(LateAnswerRead(
                id=l.id, item_id=l.item_id, exam_item_id=l.exam_item_id,
                question_text=item.question_text if item else "[question no longer available]",
                item_type=str(getattr(item.item_type, "value", item.item_type)) if item else None,
                answer=l.answer, current_answer=current.answer if current else None,
                received_at=l.received_at, seconds_late=l.seconds_late,
                last_on_time_save_at=l.last_on_time_save_at, status=l.status, decided_at=l.decided_at,
            ))
        return out

    @staticmethod
    def decide_late_answer(
        session: Session, late_id: UUID, accept: bool, current_user: CurrentUser,
    ) -> AttemptDetailRead:
        """
        Accept: the late answer replaces the saved one and is marked like any
        other (auto-marked, or sent to the marking queue); the attempt is re-scored.
        Reject: kept on record, the score is unchanged.
        """
        late = session.get(LateResponseModel, late_id)
        if late is None or late.org_id != current_user.org_id:
            raise HTTPException(status_code=404, detail="Late answer not found.")
        attempt = session.get(AttemptModel, late.attempt_id)
        exam = session.get(ExamModel, attempt.exam_id) if attempt else None
        if attempt is None or exam is None:
            raise HTTPException(status_code=404, detail="Attempt not found.")
        ExamService._assert_can_view(session, exam, current_user, P.RESULTS_MARK)
        if late.status != "pending":
            raise HTTPException(status_code=409, detail=f"This late answer was already {late.status}.")

        if accept:
            exam_item = session.exec(
                select(ExamItem).where(ExamItem.exam_id == exam.id, ExamItem.item_id == late.item_id)
            ).first()
            if exam_item is None:
                raise HTTPException(status_code=409, detail="This question is no longer on the exam.")
            item_data = AttemptService._get_items_for_scoring(session, [late.item_id]).get(late.item_id)
            response = session.exec(
                select(ResponseModel).where(
                    ResponseModel.attempt_id == attempt.id, ResponseModel.item_id == late.item_id,
                )
            ).first() or ResponseModel(
                attempt_id=attempt.id, item_id=late.item_id, exam_item_id=exam_item.id, org_id=attempt.org_id,
            )
            response.answer = late.answer
            response.updated_at = datetime.now(timezone.utc)
            response.reviewed_by = None
            response.reviewed_at = None
            if item_data:
                score = score_answer(
                    str(getattr(item_data.get("item_type"), "value", item_data.get("item_type"))),
                    item_data.get("correct_answers"), late.answer, exam_item.marks, exam_item.negative_marks,
                    auto_mark_short_answers=bool(exam.auto_mark_short_answers),
                )
                response.is_correct = score.is_correct
                response.marks_awarded = score.marks_awarded
            session.add(response)
            session.flush()
            responses = list(session.exec(select(ResponseModel).where(ResponseModel.attempt_id == attempt.id)).all())
            AttemptService.recompute_score(session, attempt, exam, responses)
            session.add(attempt)

        late.status = "accepted" if accept else "rejected"
        late.decided_by = current_user.id
        late.decided_at = datetime.now(timezone.utc)
        session.add(late)
        _log(session, exam.id, exam.org_id, current_user.id, ExamAction.UPDATED, {
            "field": "late_answer", "attempt_id": str(attempt.id), "item_id": str(late.item_id),
            "decision": late.status, "seconds_late": late.seconds_late,
        })
        session.commit()
        return AttemptService.get_attempt_detail_for_staff(session, attempt.id, current_user)

    @staticmethod
    def submit(
        session: Session,
        attempt_id: UUID,
        student_id: UUID,
        pass_mark: float | None = None,
    ) -> AttemptModel:
        attempt = AttemptService.get_attempt(session, attempt_id, student_id)  # expiry-checked

        if attempt.status != AttemptStatus.STARTED:
            return attempt
            # raise HTTPException(status_code=400, detail="Attempt already submitted.")

        exam = session.exec(select(ExamModel).where(ExamModel.id == attempt.exam_id)).first()
        if not exam:
            raise HTTPException(status_code=404, detail="Exam not found.")

        return AttemptService._finalize_submission(session, attempt, exam, pass_mark=pass_mark, auto=False)
    

    @staticmethod
    def manual_review(
        session: Session,
        response_id: UUID,
        payload: ManualReviewRequest,
        reviewer_id: UUID,
        current_user: CurrentUser | None = None,
    ) -> ResponseModel:
        resp = session.exec(
            select(ResponseModel).where(ResponseModel.id == response_id)
        ).first()

        if not resp:
            raise HTTPException(status_code=404, detail="Response not found.")

        if current_user is not None:
            # Only answers to exams the marker can reach, in their own organisation.
            owner = session.exec(
                select(AttemptModel).where(
                    AttemptModel.id == resp.attempt_id,
                    AttemptModel.org_id == current_user.org_id,
                )
            ).first()
            if owner is None:
                raise HTTPException(status_code=404, detail="Response not found.")
            exam_for_check: ExamModel = ExamService._get_exam(session, owner.exam_id, current_user.org_id)
            ExamService._assert_can_view(session, exam_for_check, current_user, P.RESULTS_MARK)

        attempt = session.exec(
            select(AttemptModel).where(AttemptModel.id == resp.attempt_id)
        ).first()
        if attempt is None:
            raise HTTPException(status_code=404, detail="Response not found.")
        if attempt.status in (AttemptStatus.STARTED, AttemptStatus.RESET):
            raise HTTPException(status_code=409, detail="This attempt hasn't been submitted yet.")
        exam = session.exec(select(ExamModel).where(ExamModel.id == attempt.exam_id)).first()
        if exam is None:
            raise HTTPException(status_code=404, detail="Exam not found.")

        exam_item = AttemptService._exam_items(session, exam.id).get(resp.item_id)
        if exam_item is None:
            raise HTTPException(status_code=422, detail="This answer isn't for a question on the exam.")
        max_marks: float = exam_item.marks
        if payload.marks_awarded < 0 or payload.marks_awarded > max_marks:
            raise HTTPException(
                status_code=422,
                detail=f"Marks must be between 0 and {max_marks:g} for this question.",
            )

        resp.marks_awarded = payload.marks_awarded
        resp.is_correct = verdict(payload.marks_awarded, max_marks)
        resp.reviewed_by = reviewer_id
        resp.review_notes = (payload.review_notes or "").strip() or None
        resp.reviewed_at = datetime.now(timezone.utc)
        session.add(resp)
        session.flush()

        attempt.scored_by = str(reviewer_id)
        AttemptService.recompute_score(session, attempt, exam)

        session.commit()
        session.refresh(resp)
        return resp

    @staticmethod
    def get_attempt(session: Session, attempt_id: UUID, user_id: UUID) -> AttemptModel:
        attempt, _ = AttemptService.get_attempt_with_exam(session, attempt_id, user_id)
        return attempt

    @staticmethod
    def get_attempt_with_exam(
        session: Session, attempt_id: UUID, user_id: UUID,
    ) -> tuple[AttemptModel, ExamModel | None]:
        """The candidate's attempt and its exam in one query, expiry enforced."""
        row = session.exec(
            select(AttemptModel, ExamModel)
            .outerjoin(ExamModel, col(ExamModel.id) == AttemptModel.exam_id)
            .where(AttemptModel.id == attempt_id)
        ).first()
        if row is None or row[0].student_id != user_id:
            raise HTTPException(status_code=404, detail="Attempt not found.")
        attempt: AttemptModel = row[0]
        exam: ExamModel | None = row[1]
        if exam is not None:
            attempt = AttemptService._enforce_time_limit_new(session, attempt, exam)
        return attempt, exam

    @staticmethod
    def get_attempt_status(
        session: Session, attempt_id: UUID, student_id: UUID
    ) -> AttemptStatusRead:
        """
        Heartbeat poll. Loads the attempt, its exam and the live violation
        count in ONE query. Still enforces expiry: an attempt past its deadline
        is auto-submitted, exactly as get_attempt() does.
        """
        return AttemptService.status_and_live(session, attempt_id, student_id, "")[0]

    @staticmethod
    def status_and_live(
        session: Session, attempt_id: UUID, student_id: UUID, version: str,
    ) -> tuple[AttemptStatusRead, LiveAttempt]:
        """The status poll from the database (expiry enforced), and the copy of
        the attempt's live state to cache. One query (plus the auto-submit's
        writes if time has just run out)."""
        # Violations count for this attempt, computed inside the same query.
        # (Inline rather than ViolationService._count_violations to avoid a
        # circular import: violation_service imports this module.)
        violation_count = (
            select(func.count())
            .select_from(ExamViolation)
            .where(
                ExamViolation.attempt_id == AttemptModel.id,
                col(ExamViolation.cleared_at).is_(None),
            )
            .correlate(AttemptModel)
            .scalar_subquery()
        )
        row = session.exec(
            select(AttemptModel, ExamModel, violation_count)
            .outerjoin(ExamModel, col(ExamModel.id) == AttemptModel.exam_id)
            .where(
                AttemptModel.id == attempt_id,
                AttemptModel.student_id == student_id,  # ownership: 404 otherwise
            )
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Attempt not found.")
        attempt: AttemptModel = row[0]
        exam: ExamModel | None = row[1]
        count: int = row[2]
        if exam is not None:
            # Only writes (auto-submit) when the deadline has passed.
            attempt = AttemptService._enforce_time_limit_new(session, attempt, exam)
        read: AttemptRead = AttemptService._to_attempt_read_new(attempt, exam)
        status = AttemptStatusRead(
            status=attempt.status,
            remaining_seconds=read.remaining_seconds,
            violation_count=count,
            max_violations=exam.max_violations if exam else None,
            server_time=read.server_time,
            clock_started=read.clock_started,
        )
        deadline = AttemptService._deadline(attempt, exam) if exam else None
        stopped_for = read.remaining_seconds if deadline is None else 0
        return status, build_live(attempt, exam, count, version, deadline, stopped_for, bool(read.clock_started))

    @staticmethod
    def exam_item_map(session: Session, exam_id: UUID) -> dict[str, str]:
        """item id -> exam item id, for checking which answers belong to the exam."""
        return {
            str(item_id): str(exam_item_id) for item_id, exam_item_id in session.exec(
                select(ExamItem.item_id, ExamItem.id).where(ExamItem.exam_id == exam_id)
            ).all()
        }

    @staticmethod
    def get_responses(session: Session, attempt_id: UUID, user_id: UUID) -> list[ResponseModel]:
        AttemptService.get_attempt(session, attempt_id, user_id)  # expiry-checked
        return session.exec(
            select(ResponseModel).where(ResponseModel.attempt_id == attempt_id)
        ).all()
    


    @staticmethod
    def responses_for_student(
        session: Session, attempt_id: UUID, user_id: UUID, with_buffered: bool = False,
    ) -> list[ResponseRead]:
        """The candidate's saved answers; marks left out unless the exam shows results.
        with_buffered: include answers received but not yet written from Redis (for
        restoring the exam page after a reload)."""
        attempt, exam = AttemptService.get_attempt_with_exam(session, attempt_id, user_id)
        hide: bool = exam is not None and not exam.show_result_immediately and not attempt.practice
        out: dict[UUID, ResponseRead] = {}
        for r in session.exec(select(ResponseModel).where(ResponseModel.attempt_id == attempt_id)).all():
            read = ResponseRead.model_validate(r, from_attributes=True)
            if hide:
                read.is_correct = read.marks_awarded = read.review_notes = None
            out[r.item_id] = read
        if with_buffered and attempt.status == AttemptStatus.STARTED:
            gen = generation(AttemptService._aware(attempt.started_at))
            for e in answer_buffer.pending_sync(attempt_id).values():
                if int(e.get("gen", 0)) != gen:
                    continue
                item_id = UUID(str(e["item_id"]))
                current = out.get(item_id)
                out[item_id] = ResponseRead(
                    id=current.id if current else uuid4(), attempt_id=attempt_id, item_id=item_id,
                    answer=e.get("answer"), time_spent_seconds=int(e.get("time_spent_seconds") or 0),
                    is_flagged=bool(e.get("is_flagged")), is_correct=None, marks_awarded=None,
                )
        return list(out.values())

    @staticmethod
    def review_for_student(session: Session, attempt_id: UUID, user_id: UUID) -> AttemptReviewRead:
        """
        A candidate's own look back at a finished attempt: only when the exam
        allows review. Marks, correct answers and comments only when it also
        shows results. Marking guides are never included.
        """
        attempt = AttemptService.get_attempt(session, attempt_id, user_id)
        if attempt.status not in CLOSED_ATTEMPT_STATUSES:
            raise HTTPException(status_code=409, detail="You can review this exam once it's submitted.")
        exam = session.get(ExamModel, attempt.exam_id)
        if exam is None:
            raise HTTPException(status_code=404, detail="Exam not found.")
        # Practice is for learning: always reviewable, with results.
        if not exam.allow_review and not attempt.practice:
            raise HTTPException(status_code=403, detail="Reviewing answers isn't allowed for this exam.")
        show: bool = bool(exam.show_result_immediately) or attempt.practice

        sections = ExamService.get_sections_with_items_internal(session, exam.id)
        exam_items = [ei for section in sections for ei in section.items]
        items: dict[UUID, ItemModel] = {
            i.id: i for i in session.exec(
                select(ItemModel).where(col(ItemModel.id).in_([ei.item_id for ei in exam_items]))
            ).all()
        } if exam_items else {}
        responses: dict[UUID, ResponseModel] = {
            r.item_id: r for r in session.exec(
                select(ResponseModel).where(ResponseModel.attempt_id == attempt.id)
            ).all()
        }
        out: list[ReviewItem] = []
        for ei in exam_items:
            item = items.get(ei.item_id)
            if item is None:
                continue
            item_type: str = str(getattr(item.item_type, "value", item.item_type))
            r = responses.get(ei.item_id)
            written: bool = item_type in ("short_answer", "essay")
            options = [
                AttemptOptionRead(key=str(o.get("key")), text=str(o.get("text", "")))
                for o in (item.options or []) if isinstance(o, dict)
            ] or None
            out.append(ReviewItem(
                item_id=item.id, question_text=item.question_text, item_type=item_type,
                options=options, answer=r.answer if r is not None else None, marks=ei.marks,
                marks_awarded=r.marks_awarded if show and r is not None else None,
                is_correct=r.is_correct if show and r is not None else None,
                correct_answers=(
                    item.correct_answers if show and item_type != "essay" and item.correct_answers else None
                ),
                review_notes=r.review_notes if show and r is not None else None,
                awaiting_marking=bool(written and r is not None and r.marks_awarded is None),
            ))
        return AttemptReviewRead(
            attempt_id=attempt.id, exam_id=exam.id, exam_title=exam.title, show_result=show,
            total_marks=exam.total_marks,
            final_score=attempt.final_score if show else None,
            percentage=attempt.percentage if show else None,
            passed=attempt.passed if show else None,
            awaiting_marking=AttemptService.awaiting_marking(session, [attempt.id]).get(attempt.id, 0),
            items=out,
        )

    @staticmethod
    def _exam_sections(session: Session, exam_id: UUID) -> list[AttemptSectionRead]:
        """The exam's sections and questions, in order, without answers (cacheable: the same for everyone)."""
        sections_raw = ExamService.get_sections_with_items_internal(session, exam_id)
        all_item_ids = [item.item_id for section in sections_raw for item in section.items]
        items_by_id = {
            item.id: ItemForDisplayRead.model_validate(item, from_attributes=True).model_dump()
            for item in ItemService.get_by_ids_for_display(session, all_item_ids)
        }
        out: list[AttemptSectionRead] = []
        for section in sections_raw:
            items: list[AttemptItemRead] = []
            for exam_item in section.items:
                content = items_by_id.get(exam_item.item_id)
                if content is None or exam_item.id is None:
                    continue
                items.append(AttemptItemRead(
                    id=exam_item.item_id,
                    exam_item_id=exam_item.id,
                    question_text=content["question_text"],
                    item_type=content["item_type"],
                    options=content.get("options"),
                    marks=exam_item.marks,
                    word_limit=content.get("word_limit"),
                ))
            out.append(AttemptSectionRead(id=section.id, title=section.title, items=items))
        return out

    @staticmethod
    def get_exam_content(session: Session, attempt_id: UUID, student_id: UUID) -> AttemptExamRead:
        attempt, found = AttemptService.get_attempt_with_exam(session, attempt_id, student_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Exam not found.")
        exam: ExamModel = found

        sections: list[AttemptSectionRead] = []
        for section in live_content.sections(exam.id, lambda: AttemptService._exam_sections(session, exam.id)):
            items = list(section.items)
            if exam.shuffle_options:
                items = AttemptService._shuffle_options(items, attempt_id)
            if exam.shuffle_questions:
                items = AttemptService._shuffle_items(items, attempt_id, section.id)
            sections.append(AttemptSectionRead(id=section.id, title=section.title, items=items))

        if exam.shuffle_questions:
            sections = AttemptService._shuffle_sections(sections, attempt_id)

        # The clock starts now, when the questions are first sent: time spent
        # loading the page on a slow connection doesn't count.
        now = datetime.now(timezone.utc)
        if attempt.status == AttemptStatus.STARTED and not AttemptService._clock_running(attempt):
            if attempt.clock_started_at is None:
                attempt.clock_started_at = now
            AttemptService._resume_clock(attempt, exam, now)
            session.add(attempt)
            session.commit()
            session.refresh(attempt)
        expires_at, remaining = AttemptService._timing(attempt, exam, now)

        return AttemptExamRead(
            attempt_id=attempt.id,
            exam_id=attempt.exam_id,
            duration_minutes=exam.duration_minutes,
            extra_time_seconds=exam.extra_time_seconds or 0,
            expires_at=expires_at,
            remaining_seconds=remaining,
            server_time=now,
            shuffle_questions=exam.shuffle_questions,
            shuffle_options=exam.shuffle_options,
            sections=sections,
        )

    

    # @staticmethod
    # def get_exam_content(session: Session, attempt_id: UUID, student_id: UUID) -> AttemptExamRead:
    #     attempt, exam = AttemptService.get_attempt_and_exam(session, attempt_id, student_id)

    #     sections_raw = ExamService.get_sections_with_items_internal(session, attempt.exam_id)
    #     all_item_ids: list[UUID] = [i.item_id for s in sections_raw for i in s.items]

    #     db_items = ItemService.get_by_ids_for_display(session, all_item_ids)
    #     items_by_id: dict[UUID, dict[str, Any]] = {
    #         it.id: ItemForDisplayRead.model_validate(it, from_attributes=True).model_dump()
    #         for it in db_items
    #     }

    #     sections: list[AttemptSectionRead] = []
    #     for section in sections_raw:
    #         section_items: list[AttemptItemRead] = []
    #         for exam_item in section.items:
    #             content = items_by_id.get(exam_item.item_id)
    #             if content is None:
    #                 continue
    #             section_items.append(AttemptItemRead(
    #                 id=exam_item.item_id,
    #                 exam_item_id=exam_item.id,
    #                 question_text=content["question_text"],
    #                 item_type=content["item_type"],
    #                 options=content.get("options"),
    #                 marks=exam_item.marks,
    #             ))
    #         if exam.shuffle_options:
    #             section_items = AttemptService._shuffle_options(section_items, attempt_id)
    #         sections.append(AttemptSectionRead(id=section.id, title=section.title, items=section_items))

    #     if exam.shuffle_questions:
    #         sections = AttemptService._shuffle_sections(sections, attempt_id)

    #     return AttemptExamRead(
    #         attempt_id=attempt.id, exam_id=attempt.exam_id,
    #         duration_minutes=exam.duration_minutes,
    #         shuffle_questions=exam.shuffle_questions,
    #         shuffle_options=exam.shuffle_options,
    #         sections=sections,
    #     )


    @staticmethod
    def _shuffle_sections(sections: list[AttemptSectionRead], attempt_id: UUID) -> list[AttemptSectionRead]:
        # Seed with attempt_id so the order is stable across repeated
        # GETs for the same attempt (autosave, page refresh, etc.)
        # but differs per student.
        rng = random.Random(str(attempt_id))
        shuffled = sections.copy()
        rng.shuffle(shuffled)
        return shuffled

    @staticmethod
    def _shuffle_items(items: list[AttemptItemRead], attempt_id: UUID, section_id: UUID) -> list[AttemptItemRead]:
        """Questions within a section, in a stable order per attempt (refreshes keep it)."""
        rng = random.Random(f"{attempt_id}:{section_id}")
        shuffled = items.copy()
        rng.shuffle(shuffled)
        return shuffled

    @staticmethod
    def _shuffle_options(items: list[AttemptItemRead], attempt_id: UUID) -> list[AttemptItemRead]:
        rng = random.Random(str(attempt_id))
        for item in items:
            if item.options and item.item_type not in FIXED_OPTION_TYPES:
                rng.shuffle(item.options)
        return items


    # @staticmethod
    # def get_cohort_attempts(
    #     session: Session,
    #     exam_id: UUID,
    #     cohort_id: UUID,
    #     current_user: CurrentUser,
    # ) -> list[CohortAttemptSummary]:
    #     attempts = session.exec(
    #         select(AttemptModel).where(
    #             AttemptModel.exam_id == exam_id,
    #             AttemptModel.org_id == current_user.org_id,
    #         )
    #     ).all()

    #     # Filter to the cohort via assignment lookup, since AttemptModel stores assignment_id
    #     assignment_ids = {a.assignment_id for a in attempts}
    #     cohort_assignments = session.exec(
    #         select(ExamAssignment.id).where(
    #             ExamAssignment.id.in_(assignment_ids),
    #             ExamAssignment.cohort_id == cohort_id,
    #         )
    #     ).all()
    #     cohort_assignment_ids = set(cohort_assignments)

    #     return [
    #         CohortAttemptSummary(
    #             id=a.id, student_id=a.student_id, status=a.status,
    #             submitted_at=a.submitted_at, final_score=a.final_score,
    #             percentage=a.percentage, passed=a.passed,
    #         )
    #         for a in attempts if a.assignment_id in cohort_assignment_ids
    #     ]
    @staticmethod
    def get_cohort_attempts(
        session: Session,
        exam_id: UUID,
        cohort_id: UUID | None,
        current_user: CurrentUser,
    ) -> list[CohortAttemptSummary]:
        """Attempts by students assigned through a cohort, or (cohort_id None) assigned one by one."""
        attempts: list[AttemptModel] = list(session.exec(
            AttemptService.cohort_attempts_stmt(session, exam_id, cohort_id, current_user)
        ).all())
        summaries: list[CohortAttemptSummary] = AttemptService.summaries(session, attempts)

        # Done with the DB: return the connection to the pool now, so it isn't
        # held while the router waits on the auth service.
        session.close()
        return summaries
    

    @staticmethod
    def cohort_attempts_stmt(
        session: Session, exam_id: UUID, cohort_id: UUID | None, current_user: CurrentUser,
    ) -> "SelectOfScalar[AttemptModel]":
        """Attempts by a cohort's students (cohort_id None: assigned one by one); checks access."""
        exam: ExamModel = ExamService._get_exam(session, exam_id, current_user.org_id)
        ExamService._assert_can_view(session, exam, current_user, P.RESULTS_VIEW)
        return (
            select(AttemptModel)
            .join(ExamAssignment, ExamAssignment.id == AttemptModel.assignment_id)
            .where(
                AttemptModel.exam_id == exam_id,
                AttemptModel.org_id == current_user.org_id,
                col(AttemptModel.practice).is_(False),
                ExamAssignment.cohort_id == cohort_id if cohort_id is not None
                else col(ExamAssignment.cohort_id).is_(None),
            )
            .order_by(col(AttemptModel.submitted_at).desc().nulls_first(), col(AttemptModel.id))
        )

    @staticmethod
    def summaries(session: Session, attempts: list[AttemptModel]) -> list[CohortAttemptSummary]:
        # Nothing is marked while the candidate is still writing.
        waiting: dict[UUID, int] = AttemptService.awaiting_marking(
            session, [a.id for a in attempts if a.status != AttemptStatus.STARTED],
        )
        late: dict[UUID, int] = AttemptService.late_pending_counts(session, [a.id for a in attempts])
        active: dict[UUID, datetime] = AttemptService.last_active(session, [a.id for a in attempts])
        return [
            CohortAttemptSummary(
                id=a.id, student_id=a.student_id, status=a.status, attempt_number=a.attempt_number,
                submitted_at=a.submitted_at, final_score=a.final_score,
                percentage=a.percentage, passed=a.passed,
                awaiting_marking=waiting.get(a.id, 0),
                late_answers=late.get(a.id, 0),
                extra_seconds=a.extra_given_seconds or 0,
                waiting_to_resume=a.resume_seconds is not None,
                last_active_at=active.get(a.id),
            )
            for a in attempts
        ]

    @staticmethod
    def last_active(session: Session, attempt_ids: list[UUID]) -> dict[UUID, datetime]:
        """Per attempt: the last time the candidate's device saved anything
        (answers are saved as they're given, and every 30 seconds while open)."""
        if not attempt_ids:
            return {}
        rows = session.exec(
            select(ResponseModel.attempt_id, func.max(ResponseModel.updated_at))
            .where(col(ResponseModel.attempt_id).in_(attempt_ids))
            .group_by(col(ResponseModel.attempt_id))
        ).all()
        return {attempt_id: AttemptService._aware(when) for attempt_id, when in rows if when is not None}

    # ------------------------------------------------------------ extra time
    #
    # Set-based so a whole hall costs the same as one student: one query to
    # find the attempts, then a handful of UPDATEs over id lists (chunked to
    # stay under the driver's parameter limit), never a loop of queries.

    @staticmethod
    def _plan_extra_time(
        session: Session, scope: ExtraTimeScope, current_user: CurrentUser, now: datetime,
    ) -> _ExtraTimePlan:
        cols = (
            select(
                AttemptModel.id, AttemptModel.assignment_id, AttemptModel.exam_id, AttemptModel.status,
                AttemptModel.clock_started_at, AttemptModel.resume_seconds, AttemptModel.extra_seconds,
                AttemptModel.submitted_at, ExamModel.duration_minutes, ExamModel.extra_time_seconds,
            )
            .join(ExamModel, col(ExamModel.id) == col(AttemptModel.exam_id))
            .where(AttemptModel.org_id == current_user.org_id)
        )
        rows: list[Any] = []
        listed: list[UUID] = list(dict.fromkeys(scope.attempt_ids or []))
        if listed:
            for chunk in _chunks(listed):
                rows.extend(session.exec(cols.where(col(AttemptModel.id).in_(chunk))).all())
        else:
            exam = session.get(ExamModel, scope.exam_id)
            if exam is None or exam.org_id != current_user.org_id:
                raise HTTPException(status_code=404, detail="Exam not found.")
            since: datetime = now - timedelta(minutes=scope.ran_out_within_minutes)
            stmt = cols.where(
                AttemptModel.exam_id == exam.id,
                col(AttemptModel.practice).is_(False),
                or_(
                    AttemptModel.status == AttemptStatus.STARTED,
                    and_(
                        col(AttemptModel.status).in_((AttemptStatus.SUBMITTED, AttemptStatus.SCORED)),
                        col(AttemptModel.submitted_at) >= since,
                    ),
                ),
            )
            if scope.cohort_id is not None:
                stmt = stmt.join(ExamAssignment, col(ExamAssignment.id) == col(AttemptModel.assignment_id))
                stmt = stmt.where(
                    col(ExamAssignment.cohort_id).is_(None) if scope.cohort_id == "individual"
                    else ExamAssignment.cohort_id == scope.cohort_id
                )
            rows = list(session.exec(stmt).all())

        plan = _ExtraTimePlan()
        found: set[UUID] = set()
        for r in rows:
            found.add(r.id)
            plan.exam_ids.add(r.exam_id)
            deadline: datetime | None = (
                None if r.clock_started_at is None or r.resume_seconds is not None
                else AttemptService._aware(r.clock_started_at) + timedelta(
                    minutes=r.duration_minutes, seconds=(r.extra_time_seconds or 0) + (r.extra_seconds or 0),
                )
            )
            if r.status == AttemptStatus.STARTED:
                if r.resume_seconds is not None:
                    plan.waiting.append(r.id)            # reopened earlier, not back yet
                elif deadline is None or now < deadline:
                    plan.running.append(r.id)
                else:
                    # Time ran out but nothing has closed it yet: reopen straight
                    # away, no point scoring a script only to reopen it.
                    plan.reopen.append(r.id)
                    plan.reopen_assignments.append(r.assignment_id)
            elif (
                r.status in (AttemptStatus.SUBMITTED, AttemptStatus.SCORED)
                and deadline is not None and r.submitted_at is not None
                and AttemptService._aware(r.submitted_at) >= deadline - CLOCK_SLACK
            ):
                plan.reopen.append(r.id)
                plan.reopen_assignments.append(r.assignment_id)
            else:
                plan.skipped.append(ExtraTimeSkipped(
                    attempt_id=r.id,
                    detail={
                        AttemptStatus.TERMINATED: "Ended for violations.",
                        AttemptStatus.RESET: "Reset; not started again yet.",
                    }.get(r.status, "Submitted by the candidate before time ran out."),
                ))
        if listed:
            plan.skipped.extend(
                ExtraTimeSkipped(attempt_id=i, detail="Attempt not found.") for i in listed if i not in found
            )
        else:
            plan.skipped = []      # everyone else simply isn't affected
        return plan

    @staticmethod
    def preview_extra_time(
        session: Session, scope: ExtraTimeScope, current_user: CurrentUser,
    ) -> ExtraTimePreview:
        plan = AttemptService._plan_extra_time(session, scope, current_user, datetime.now(timezone.utc))
        return ExtraTimePreview(
            running=len(plan.running) + len(plan.waiting), reopening=len(plan.reopen), skipped=plan.skipped,
        )

    @staticmethod
    def give_extra_time(
        session: Session, payload: ExtraTimeRequest, current_user: CurrentUser,
    ) -> ExtraTimeSummary:
        """
        Add time after a disruption, keeping every answer.
        - Still writing: the time is added to their deadline.
        - Ran out of time: reopened; the clock is stopped until they come back,
          then they get the time from that moment. Answers held as late are
          put back. The score is cleared until it's submitted again.
        - Submitted by the candidate, ended for violations, or reset: left alone.
        """
        now = datetime.now(timezone.utc)
        seconds: int = payload.minutes * 60
        plan = AttemptService._plan_extra_time(session, payload, current_user, now)

        for chunk in _chunks(plan.running):
            session.exec(
                update(AttemptModel)
                .where(
                    col(AttemptModel.id).in_(chunk), AttemptModel.status == AttemptStatus.STARTED,
                    col(AttemptModel.resume_seconds).is_(None),
                )
                .values(
                    extra_seconds=col(AttemptModel.extra_seconds) + seconds,
                    extra_given_seconds=col(AttemptModel.extra_given_seconds) + seconds,
                )
            )
        for chunk in _chunks(plan.waiting):
            session.exec(
                update(AttemptModel)
                .where(col(AttemptModel.id).in_(chunk), col(AttemptModel.resume_seconds).is_not(None))
                .values(
                    resume_seconds=col(AttemptModel.resume_seconds) + seconds,
                    extra_given_seconds=col(AttemptModel.extra_given_seconds) + seconds,
                )
            )
        for chunk in _chunks(plan.reopen):
            session.exec(
                update(AttemptModel)
                .where(
                    col(AttemptModel.id).in_(chunk),
                    col(AttemptModel.status).in_((AttemptStatus.STARTED, AttemptStatus.SUBMITTED, AttemptStatus.SCORED)),
                )
                .values(
                    status=AttemptStatus.STARTED, resume_seconds=seconds, submitted_at=None,
                    extra_given_seconds=col(AttemptModel.extra_given_seconds) + seconds,
                    raw_score=None, final_score=None, percentage=None, passed=None,
                    scored_at=None, scored_by=None,
                )
            )
        for chunk in _chunks(plan.reopen_assignments):
            session.exec(
                update(ExamAssignment)
                .where(col(ExamAssignment.id).in_(chunk))
                .values(status=AssignmentStatus.STARTED)
            )
        AttemptService._restore_late_answers(session, plan.reopen, current_user.id, now)

        for exam_id in plan.exam_ids:
            _log(session, exam_id, current_user.org_id, current_user.id, "attempt_extra_time", {
                "minutes": payload.minutes, "reason": payload.reason,
                "running": len(plan.running) + len(plan.waiting), "reopened": len(plan.reopen),
                "scope": "selected" if payload.attempt_ids else (
                    "exam" if payload.cohort_id is None else f"group:{payload.cohort_id}"
                ),
                "attempt_ids": [str(i) for i in plan.running + plan.waiting + plan.reopen],
            })
        session.commit()
        return ExtraTimeSummary(
            minutes=payload.minutes, running=len(plan.running) + len(plan.waiting),
            reopening=len(plan.reopen), skipped=plan.skipped,
        )

    @staticmethod
    def _restore_late_answers(
        session: Session, attempt_ids: list[UUID], actor_id: UUID, now: datetime,
    ) -> None:
        """Late answers on reopened attempts were work in progress: make them
        the saved answers again (two reads and a batched write)."""
        if not attempt_ids:
            return
        lates: list[LateResponseModel] = []
        for chunk in _chunks(attempt_ids):
            lates.extend(session.exec(
                select(LateResponseModel).where(
                    col(LateResponseModel.attempt_id).in_(chunk), LateResponseModel.status == "pending",
                )
            ).all())
        if not lates:
            return
        late_attempts: list[UUID] = list({l.attempt_id for l in lates})
        existing: dict[tuple[UUID, UUID], ResponseModel] = {}
        for chunk in _chunks(late_attempts):
            for r in session.exec(select(ResponseModel).where(col(ResponseModel.attempt_id).in_(chunk))).all():
                existing[(r.attempt_id, r.item_id)] = r
        for late in lates:
            current = existing.get((late.attempt_id, late.item_id))
            if _late_changes_nothing(late.answer, current.answer if current else None):
                late.status = "rejected"      # blank or unchanged: keep the saved answer
                late.decided_by = actor_id
                late.decided_at = now
                session.add(late)
                continue
            response = existing.get((late.attempt_id, late.item_id)) or ResponseModel(
                attempt_id=late.attempt_id, item_id=late.item_id,
                exam_item_id=late.exam_item_id, org_id=late.org_id,
            )
            response.answer = late.answer
            response.updated_at = late.received_at
            session.add(response)
            late.status = "accepted"
            late.decided_by = actor_id
            late.decided_at = now
            session.add(late)

    @staticmethod
    def attempts_page(
        session: Session, exam_id: UUID, cohort_id: UUID | None, current_user: CurrentUser,
        page: int, page_size: int,
    ) -> AttemptPage:
        """One page of attempts, with stats over all of them (fully marked ones only)."""
        stmt = AttemptService.cohort_attempts_stmt(session, exam_id, cohort_id, current_user)
        rows, total = page_of(session, stmt, page, page_size)
        ids_subq = stmt.order_by(None).with_only_columns(col(AttemptModel.id)).subquery()
        pending_ids = select(ResponseModel.attempt_id).where(col(ResponseModel.marks_awarded).is_(None))
        scored = session.exec(
            select(
                func.count(),
                func.avg(AttemptModel.percentage),
                func.count().filter(col(AttemptModel.passed).is_(True)),
            ).where(
                col(AttemptModel.id).in_(select(ids_subq)),
                col(AttemptModel.percentage).is_not(None),
                col(AttemptModel.id).not_in(pending_ids),
            )
        ).one()
        n_scored: int = int(scored[0] or 0)
        return AttemptPage(
            items=AttemptService.summaries(session, rows), total=total, page=page, page_size=page_size,
            total_pages=total_pages(total, page_size),
            scored=n_scored,
            mean_percentage=round(float(scored[1]), 2) if n_scored else None,
            pass_rate=round(int(scored[2] or 0) / n_scored * 100, 2) if n_scored else None,
        )

    @staticmethod
    def _get_items_for_scoring(session: Session, item_ids: list[UUID]) -> dict[UUID, dict[str, Any]]: # list[ItemForScoringRead]:
        items = ItemService.get_by_ids_for_scoring(session, item_ids)
        # return [ItemForScoringRead.model_validate(i, from_attributes=True) for i in items]
        return {
            item.id: ItemForScoringRead.model_validate(item, from_attributes=True).model_dump()
            for item in items
        }



    @staticmethod
    def get_attempt_detail_for_staff(
        session: Session,
        attempt_id: UUID,
        current_user: CurrentUser,
    ) -> AttemptDetailRead:
        attempt = session.exec(
            select(AttemptModel).where(
                AttemptModel.id == attempt_id,
                AttemptModel.org_id == current_user.org_id,
            )
        ).first()
        if not attempt:
            raise HTTPException(status_code=404, detail="Attempt not found.")
        ExamService._assert_can_view(
            session, ExamService._get_exam(session, attempt.exam_id, current_user.org_id),
            current_user, P.RESULTS_VIEW,
        )

        responses = session.exec(
            select(ResponseModel).where(ResponseModel.attempt_id == attempt_id)
        ).all()

        items: dict[UUID, ItemModel] = {
            i.id: i for i in session.exec(
                select(ItemModel).where(col(ItemModel.id).in_({r.item_id for r in responses}))
            ).all()
        } if responses else {}
        exam_items = AttemptService._exam_items(session, attempt.exam_id)
        order: dict[UUID, int] = {ei.item_id: ei.order for ei in exam_items.values()}

        response_details = []
        for r in sorted(responses, key=lambda r: order.get(r.item_id, 10**6)):
            item = items.get(r.item_id)
            exam_item = exam_items.get(r.item_id)
            response_details.append(AttemptResponseDetail(
                item_id=r.item_id,
                response_id=r.id,
                exam_item_id=exam_item.id if exam_item else r.exam_item_id,
                item_type=getattr(item.item_type, "value", None) if item else None,
                question_text=item.question_text if item else "[question no longer available]",
                answer=r.answer,
                correct_answers=item.correct_answers if item else None,
                is_correct=r.is_correct,
                marks_awarded=r.marks_awarded,
                max_marks=exam_item.marks if exam_item else (item.marks if item else None),
                marking_guide=item.marking_guide if item else None,
                review_notes=r.review_notes,
                reviewed_at=r.reviewed_at,
            ))

        return AttemptDetailRead(
            id=attempt.id, student_id=attempt.student_id, exam_id=attempt.exam_id,
            status=attempt.status, started_at=attempt.started_at, submitted_at=attempt.submitted_at,
            raw_score=attempt.raw_score, final_score=attempt.final_score,
            percentage=attempt.percentage, passed=attempt.passed,
            awaiting_marking=sum(1 for r in responses if r.marks_awarded is None),
            responses=response_details,
            late_answers=AttemptService.late_answers_for(session, attempt, items, list(responses)),
        )



    @staticmethod
    def reset_attempt(
        session: Session,
        attempt_id: UUID,
        payload: ResetAttemptRequest,
        current_user: CurrentUser,
    ) -> AttemptModel:
        # Lock the row so a violation or autosave arriving mid-reset can't
        # interleave with the clean-up below.
        attempt: AttemptModel | None = session.exec(
            select(AttemptModel)
            .where(
                AttemptModel.id == attempt_id,
                AttemptModel.org_id == current_user.org_id,
            )
            .with_for_update()
        ).first()
        if not attempt:
            raise HTTPException(status_code=404, detail="Attempt not found.")

        # 1. Wipe responses (and any late answers) so the student gets a clean slate.
        session.exec(
            delete(ResponseModel).where(ResponseModel.attempt_id == attempt_id)
        )
        session.exec(
            delete(LateResponseModel).where(LateResponseModel.attempt_id == attempt_id)
        )

        # 2. Soft-clear violations: keep the rows as evidence, but stop them
        #    counting toward max_violations. Already-cleared rows keep their
        #    original cleared_at.
        active_violation_filter = (
            ExamViolation.attempt_id == attempt_id,
            col(ExamViolation.cleared_at).is_(None),
        )
        violations_cleared: int = session.exec(
            select(func.count()).select_from(ExamViolation).where(*active_violation_filter)
        ).one()

        if violations_cleared:
            session.exec(
                update(ExamViolation)
                .where(*active_violation_filter)
                .values(cleared_at=datetime.now(timezone.utc))
            )

        # 3. Reset the attempt itself. start() reactivates this same row.
        attempt.status = AttemptStatus.RESET
        attempt.extra_seconds = 0
        attempt.extra_given_seconds = 0
        attempt.resume_seconds = None
        attempt.submitted_at = None
        attempt.raw_score = None
        attempt.final_score = None
        attempt.percentage = None
        attempt.passed = None
        attempt.scored_at = None
        attempt.scored_by = None
        session.add(attempt)
        AttemptService._set_assignment_status(session, attempt, AssignmentStatus.ASSIGNED)

        # 4. Optionally reschedule the assignment.
        if payload.new_scheduled_at:
            assignment: ExamAssignment | None = session.exec(
                select(ExamAssignment).where(ExamAssignment.id == attempt.assignment_id)
            ).first()
            if assignment:
                exam: ExamModel | None = session.exec(
                    select(ExamModel).where(ExamModel.id == attempt.exam_id)
                ).first()
                assignment.scheduled_at = payload.new_scheduled_at
                assignment.deadline_override = (
                    payload.new_scheduled_at + AttemptService._allowed(exam)
                    if exam else None
                )
                session.add(assignment)

        # 5. Audit trail, including how many violations were cleared.
        _log(
            session,
            attempt.exam_id,
            current_user.org_id,
            current_user.id,
            "attempt_reset",
            {
                "attempt_id": str(attempt_id),
                "reason": payload.reason,
                "violations_cleared": violations_cleared,
            },
        )

        # Single commit: responses, violations, attempt, assignment and log
        # all succeed or all roll back together.
        session.commit()
        session.refresh(attempt)
        return attempt


    # @staticmethod
    # def reset_attempt(
    #     session: Session,
    #     attempt_id: UUID,
    #     payload: ResetAttemptRequest,
    #     current_user: CurrentUser,
    # ) -> AttemptModel:
    #     attempt = session.exec(
    #         select(AttemptModel).where(
    #             AttemptModel.id == attempt_id,
    #             AttemptModel.org_id == current_user.org_id,
    #         )
    #     ).first()
    #     if not attempt:
    #         raise HTTPException(status_code=404, detail="Attempt not found.")

    #     # Wipe responses so the student gets a clean slate
    #     session.exec(
    #         delete(ResponseModel).where(ResponseModel.attempt_id == attempt_id)
    #     )

    #     attempt.status = AttemptStatus.RESET
    #     attempt.submitted_at = None
    #     attempt.raw_score = None
    #     attempt.final_score = None
    #     attempt.percentage = None
    #     attempt.passed = None
    #     attempt.scored_at = None
    #     attempt.scored_by = None
    #     session.add(attempt)

    #     if payload.new_scheduled_at:
    #         assignment = session.exec(
    #             select(ExamAssignment).where(ExamAssignment.id == attempt.assignment_id)
    #         ).first()
    #         if assignment:
    #             exam = session.exec(select(ExamModel).where(ExamModel.id == attempt.exam_id)).first()
    #             assignment.scheduled_at = payload.new_scheduled_at
    #             assignment.deadline_override = (
    #                 payload.new_scheduled_at + timedelta(minutes=exam.duration_minutes)
    #                 if exam else None
    #             )
    #             session.add(assignment)

    #     _log(session, attempt.exam_id, current_user.org_id, current_user.id,
    #         "attempt_reset", {"attempt_id": str(attempt_id), "reason": payload.reason})

    #     session.commit()
    #     session.refresh(attempt)
    #     return attempt





    @staticmethod
    def awaiting_marking(session: Session, attempt_ids: list[UUID]) -> dict[UUID, int]:
        """Per attempt: answers still waiting for a person to mark them."""
        if not attempt_ids:
            return {}
        rows = session.exec(
            select(ResponseModel.attempt_id, func.count())
            .where(col(ResponseModel.attempt_id).in_(attempt_ids), col(ResponseModel.marks_awarded).is_(None))
            .group_by(ResponseModel.attempt_id)
        ).all()
        return {attempt_id: int(n) for attempt_id, n in rows}

    @staticmethod
    def attempt_of(session: Session, response: ResponseModel) -> AttemptModel | None:
        return session.get(AttemptModel, response.attempt_id)

    @staticmethod
    def _exam_items(session: Session, exam_id: UUID) -> dict[UUID, ExamItem]:
        """The exam's questions keyed by ITEM id (one entry per question per exam)."""
        return {
            ei.item_id: ei for ei in session.exec(select(ExamItem).where(ExamItem.exam_id == exam_id)).all()
        }

    @staticmethod
    def recompute_score(
        session: Session,
        attempt: AttemptModel,
        exam: ExamModel,
        responses: list[ResponseModel] | None = None,
        pass_mark: float | None = None,
    ) -> int:
        """
        Totals, percentage and pass/fail from the answers' marks. Out of the
        whole exam (questions left unanswered count as 0), not just the ones
        answered. Returns how many answers still wait for a person to mark;
        pass/fail is only decided once that's 0. Doesn't commit.
        """
        if responses is None:
            responses = list(session.exec(
                select(ResponseModel).where(ResponseModel.attempt_id == attempt.id)
            ).all())
        total_possible: float = sum(ei.marks for ei in AttemptService._exam_items(session, exam.id).values())
        if total_possible <= 0:
            total_possible = exam.total_marks or 0.0

        on_exam = AttemptService._exam_items(session, exam.id)
        responses = [r for r in responses if r.item_id in on_exam]
        awarded: list[float] = [r.marks_awarded for r in responses if r.marks_awarded is not None]
        pending: int = sum(1 for r in responses if r.marks_awarded is None)

        attempt.raw_score = sum(m for m in awarded if m > 0)
        attempt.final_score = max(0.0, sum(awarded))
        attempt.percentage = round(attempt.final_score / total_possible * 100, 2) if total_possible else 0.0
        attempt.scored_at = datetime.now(timezone.utc)

        threshold = pass_threshold(pass_mark if pass_mark is not None else exam.pass_mark)
        attempt.passed = None if pending or threshold is None else attempt.percentage >= threshold - 1e-9
        session.add(attempt)
        return pending

    @staticmethod
    def _finalize_submission(
        session: Session,
        attempt: AttemptModel,
        exam: ExamModel,
        pass_mark: float | None = None,
        auto: bool = False,
        final_status: AttemptStatus = AttemptStatus.SUBMITTED,   # NEW
    ) -> AttemptModel:
        """
        Scores and closes out an attempt. Shared by student-triggered submit,
        lazy time-expiry auto-submit, and violation-triggered termination —
        all three score identically; only the resulting status differs.
        """
        # Answers still buffered in Redis are part of the attempt: write them first.
        buffered, buffered_key = answer_buffer.take_sync(attempt.id)
        if buffered and attempt.status == AttemptStatus.STARTED:
            AttemptService._apply_buffered(session, attempt, buffered, AttemptService._responses_by_item(
                session, [attempt.id], [UUID(str(e["item_id"])) for e in buffered],
            ))
        responses = session.exec(
            select(ResponseModel).where(ResponseModel.attempt_id == attempt.id)
        ).all()

        item_ids = [r.item_id for r in responses]
        item_bank = AttemptService._get_items_for_scoring(session, item_ids)
        exam_items = AttemptService._exam_items(session, exam.id)

        for resp in responses:
            item_data = item_bank.get(resp.item_id)
            exam_item = exam_items.get(resp.item_id)
            if not item_data or exam_item is None:
                # Not a question on this exam: never scored.
                resp.is_correct = None
                resp.marks_awarded = 0.0
                session.add(resp)
                continue
            # The exam's snapshot of the marks, so editing a question later
            # doesn't change an exam that has already run.
            marks: float = exam_item.marks if exam_item else item_data.get("marks", 1.0)
            neg: float = exam_item.negative_marks if exam_item else item_data.get("negative_marks", 0.0)
            score = score_answer(
                str(getattr(item_data.get("item_type"), "value", item_data.get("item_type"))),
                item_data.get("correct_answers"), resp.answer, marks, neg,
                auto_mark_short_answers=bool(exam.auto_mark_short_answers),
            )
            resp.is_correct = score.is_correct
            resp.marks_awarded = score.marks_awarded
            session.add(resp)

        attempt.status = final_status
        now = datetime.now(timezone.utc)
        # Closed because time ran out (possibly noticed later): record the deadline itself.
        deadline = AttemptService._deadline(attempt, exam)
        attempt.submitted_at = min(now, deadline) if auto and deadline is not None else now
        attempt.scored_by = (
            "violation_termination" if final_status == AttemptStatus.TERMINATED
            else "auto_expired" if auto
            else "auto"
        )
        AttemptService.recompute_score(session, attempt, exam, list(responses), pass_mark=pass_mark)

        session.add(attempt)
        AttemptService._set_assignment_status(session, attempt, AssignmentStatus.SUBMITTED)
        if attempt.practice:
            _record_practice(session, attempt)
        session.commit()
        answer_buffer.ack_sync(buffered_key)
        session.refresh(attempt)
        return attempt



    @staticmethod
    def _enforce_time_limit(session: Session, attempt: AttemptModel) -> AttemptModel:
        if attempt.status != AttemptStatus.STARTED:
            return attempt

        exam = session.exec(select(ExamModel).where(ExamModel.id == attempt.exam_id)).first()
        if not exam:
            return attempt

        deadline = AttemptService._deadline(attempt, exam)
        if deadline is None or datetime.now(timezone.utc) < deadline:
            return attempt

        return AttemptService._finalize_submission(session, attempt, exam, auto=True)


    @staticmethod
    def _enforce_time_limit_new(
        session: Session, attempt: AttemptModel, exam: ExamModel
    ) -> AttemptModel:
        if attempt.status != AttemptStatus.STARTED:
            return attempt
        deadline = AttemptService._deadline(attempt, exam)
        if deadline is None or datetime.now(timezone.utc) < deadline:
            return attempt
        return AttemptService._finalize_submission(session, attempt, exam, auto=True)


    @staticmethod
    def _to_attempt_read(
        session: Session, attempt: AttemptModel, for_student: bool = False, exam: ExamModel | None = None,
    ) -> AttemptRead:
        """
        for_student: the candidate's own view. If the exam doesn't show results,
        scores and pass/fail are left out. Pass `exam` when it's already loaded.
        """
        if exam is None or exam.id != attempt.exam_id:
            exam = session.exec(select(ExamModel).where(ExamModel.id == attempt.exam_id)).first()
        show_result: bool = (bool(exam.show_result_immediately) if exam else True) or attempt.practice
        hide: bool = for_student and not show_result
        now = datetime.now(timezone.utc)

        expires_at, remaining = AttemptService._timing(attempt, exam, now)

        return AttemptRead(
            id=attempt.id, exam_id=attempt.exam_id, assignment_id=attempt.assignment_id, student_id=attempt.student_id,
            status=attempt.status, attempt_number=attempt.attempt_number,
            started_at=attempt.started_at, submitted_at=attempt.submitted_at,
            raw_score=None if hide else attempt.raw_score,
            final_score=None if hide else attempt.final_score,
            percentage=None if hide else attempt.percentage,
            passed=None if hide else attempt.passed,
            expires_at=expires_at, remaining_seconds=remaining, server_time=now,
            show_result=show_result,
            allow_review=(bool(exam.allow_review) if exam else False) or attempt.practice,
            practice=attempt.practice,
            clock_started=AttemptService._clock_running(attempt),
            awaiting_marking=(
                0 if attempt.status == AttemptStatus.STARTED
                else AttemptService.awaiting_marking(session, [attempt.id]).get(attempt.id, 0)
            ),
        )

    @staticmethod
    def _to_attempt_read_new(attempt: AttemptModel, exam: ExamModel | None) -> AttemptRead:
        now = datetime.now(timezone.utc)
        expires_at, remaining = AttemptService._timing(attempt, exam, now)
        return AttemptRead(
            id=attempt.id, exam_id=attempt.exam_id, assignment_id=attempt.assignment_id,
            student_id=attempt.student_id, status=attempt.status,
            attempt_number=attempt.attempt_number, started_at=attempt.started_at,
            submitted_at=attempt.submitted_at, raw_score=attempt.raw_score,
            final_score=attempt.final_score, percentage=attempt.percentage,
            passed=attempt.passed, expires_at=expires_at,
            remaining_seconds=remaining, server_time=now,
            clock_started=AttemptService._clock_running(attempt),
            practice=attempt.practice,
        )


    @staticmethod
    def sweep_expired_attempts(session: Session) -> int:
        now = datetime.now(timezone.utc)
        candidates = session.exec(
            select(AttemptModel).where(AttemptModel.status == AttemptStatus.STARTED)
        ).all()
        expired = 0
        for attempt in candidates:
            exam = session.exec(select(ExamModel).where(ExamModel.id == attempt.exam_id)).first()
            if not exam:
                continue
            deadline = AttemptService._deadline(attempt, exam)
            if deadline is not None and now >= deadline:
                asyncio.run(AttemptService._finalize_submission(session, attempt, exam, auto=True))
                expired += 1
        return expired








    @staticmethod
    def load_exam_export_data(
        session: Session,
        exam_id: UUID,
        org_id: UUID,
        current_user: CurrentUser | None = None,
    ) -> ExamExportData:
        """Load the exam, attempts, and responses using SQLModel."""

        exam = session.exec(
            select(ExamModel).where(
                ExamModel.id == exam_id,
                ExamModel.org_id == org_id,
            )
        ).first()

        if exam is None:
            raise HTTPException(
                status_code=404,
                detail="Exam not found.",
            )
        if current_user is not None:
            ExamService._assert_can_view(session, exam, current_user, P.RESULTS_EXPORT)

        sections = ExamService.get_sections_with_items_internal(
            session,
            exam_id,
        )

        exam_items = [
            item
            for section in sections
            for item in section.items
        ]

        attempts = list(
            session.exec(
                select(AttemptModel).where(
                    AttemptModel.exam_id == exam_id,
                    AttemptModel.org_id == org_id,
                    col(AttemptModel.practice).is_(False),
                )
            ).all()
        )

        if not attempts:
            raise HTTPException(
                status_code=404,
                detail="No attempts found for this exam.",
            )

        attempt_ids = [attempt.id for attempt in attempts]

        responses = list(
            session.exec(
                select(ResponseModel).where(
                    ResponseModel.attempt_id.in_(attempt_ids),
                    ResponseModel.org_id == org_id,
                )
            ).all()
        )

        return ExamExportData(
            exam_items=exam_items,
            attempts=attempts,
            responses=responses,
        )


def answer_is_present(answer: Any) -> bool:
    """Check for an answer without rejecting valid 0 or False values."""

    if answer is None:
        return False

    if isinstance(answer, str):
        return bool(answer.strip())

    if isinstance(answer, (list, dict, tuple, set)):
        return len(answer) > 0

    return True


def build_exam_attempts_workbook(
    export_data: ExamExportData,
    users_by_id: dict,
) -> BytesIO:
    """Create the Excel workbook from loaded exam and student data."""

    exam_items = export_data.exam_items
    attempts = export_data.attempts
    responses = export_data.responses

    # Group responses by attempt.
    responses_by_attempt: dict[UUID, list[ResponseModel]] = {
        attempt.id: [] for attempt in attempts
    }

    for response in responses:
        responses_by_attempt.setdefault(
            response.attempt_id, []
        ).append(response)

    # Sort by score, highest first. Missing scores rank below scored attempts.
    ranked_attempts = sorted(
        attempts,
        key=lambda attempt: (
            attempt.final_score is not None,
            (
                float(attempt.final_score)
                if attempt.final_score is not None
                else 0.0
            ),
        ),
        reverse=True,
    )

    # Competition ranking: 1, 1, 3 for tied first-place scores.
    ranks: dict[UUID, int] = {}
    previous_score = object()
    current_rank = 0

    for position, attempt in enumerate(ranked_attempts, start=1):
        score = attempt.final_score

        if score != previous_score:
            current_rank = position
            previous_score = score

        ranks[attempt.id] = current_rank

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Exam Results"

    headers = [
        "Name",
        "Enrollment No.",
        "Email address",
        "State",
        "Started on",
        "Completed",
        "Time taken",
        "Total Questions",
        "Questions Attempted",
        "Questions Correct",
        "Questions Incorrect",
        "Percentage",
        "Rank",
        "Grade/20.00",
    ]

    for index, exam_item in enumerate(exam_items, start=1):
        marks = getattr(exam_item, "marks", None)
        marks = float(marks) if marks is not None else 1.0
        headers.append(f"Q. {index} /{marks:.2f}")

    worksheet.append(headers)

    for cell in worksheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(
            fill_type="solid",
            fgColor="1F4E78",
        )

    for attempt in ranked_attempts:
        # AuthClient returns UserSummary objects, not dictionaries.
        student = users_by_id.get(str(attempt.student_id))

        if student:
            student_name = " ".join(
                value
                for value in (
                    student.firstname,
                    student.lastname,
                )
                if value
            ).strip()
            email_address = student.email or ""
        else:
            student_name = ""
            email_address = ""

        if not student_name:
            student_name = str(attempt.student_id)

        attempt_responses = responses_by_attempt.get(
            attempt.id, []
        )

        response_by_exam_item = {
            response.exam_item_id: response
            for response in attempt_responses
            if response.exam_item_id is not None
        }

        # Legacy fallback; safe only if each underlying item appears once
        # in the exam when exam_item_id is absent.
        response_by_item = {
            response.item_id: response
            for response in attempt_responses
        }

        question_results = []
        questions_attempted = 0
        questions_correct = 0
        questions_incorrect = 0

        for exam_item in exam_items:
            response = response_by_exam_item.get(exam_item.id)

            if response is None:
                response = response_by_item.get(exam_item.item_id)

            if response is None or not answer_is_present(
                response.answer
            ):
                question_results.append("-")
                continue

            questions_attempted += 1

            if response.is_correct is True:
                questions_correct += 1
                question_results.append(1)
            elif response.is_correct is False:
                questions_incorrect += 1
                question_results.append(0)
            else:
                # Answer exists but correctness is not yet determined.
                question_results.append("-")

        # Time taken counts from when the clock started (questions sent).
        started_at = attempt.clock_started_at or attempt.started_at
        submitted_at = attempt.submitted_at

        started_on = (
            started_at.strftime("%Y-%m-%d %H:%M:%S")
            if started_at
            else ""
        )

        completed = (
            submitted_at.strftime("%Y-%m-%d %H:%M:%S")
            if submitted_at
            else ""
        )

        time_taken = ""

        if started_at:
            end_time = submitted_at or datetime.now(
                started_at.tzinfo
            )

            elapsed_seconds = max(
                0,
                int((end_time - started_at).total_seconds()),
            )
            minutes, seconds = divmod(elapsed_seconds, 60)
            time_taken = f"{minutes}m {seconds}s"

        percentage = (
            float(attempt.percentage)
            if attempt.percentage is not None
            else 0.0
        )
        grade = round(percentage / 5, 2)

        worksheet.append(
            [
                student_name,
                "",  # Populate from the actual enrollment-number source.
                email_address,
                "",  # Populate if student state is available.
                started_on,
                completed,
                time_taken,
                len(exam_items),
                questions_attempted,
                questions_correct,
                questions_incorrect,
                percentage,
                ranks.get(attempt.id, ""),
                grade,
                *question_results,
            ]
        )

    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions

    fixed_widths = {
        "A": 28,
        "B": 24,
        "C": 32,
        "D": 16,
        "E": 22,
        "F": 22,
        "G": 16,
        "H": 16,
        "I": 22,
        "J": 20,
        "K": 22,
        "L": 14,
        "M": 10,
        "N": 14,
    }

    for column, width in fixed_widths.items():
        worksheet.column_dimensions[column].width = width

    for column_index in range(15, worksheet.max_column + 1):
        worksheet.column_dimensions[
            get_column_letter(column_index)
        ].width = 14

    output = BytesIO()
    workbook.save(output)
    output.seek(0)

    return output
