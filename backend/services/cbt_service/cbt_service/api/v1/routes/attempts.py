import logging
from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from cbt_service.schemas.exam_schemas import UserSummary
from cbt_service.core.redis.redis_client import redis_client
from cbt_service.clients.auth_client import AuthClient
from cbt_service.database.models.exam import ExamModel
from cbt_service.database.database import SessionDep, release_connection
from cbt_service.dependencies import get_current_user
from cbt_service.schemas.attempt_schemas import AttemptPage, AttemptReviewRead, LateAnswerDecision, LateSaveRead
from cbt_service.services.paging import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from cbt_service.database.models.attempt import LateResponseModel
from fastapi.responses import JSONResponse
from cbt_service.schemas.attempt_schemas import (
    AttemptDetailRead,
    AttemptExamRead,
    AttemptStatusRead,
    CohortAttemptSummary,
    ResetAttemptRequest,
    ExtraTimePreview,
    ExtraTimeRequest,
    ExtraTimeScope,
    ExtraTimeSummary,
    StartAttemptRequest,
    SaveResponseRequest,
    ManualReviewRequest,
    AttemptRead,
    ResponseRead,
    CurrentUser,
)
from cbt_service.services.attempt_service import AttemptService, build_exam_attempts_workbook
from cbt_service.schemas.marking_schemas import ReviewResult
from cbt_service.database.models.attempt import ResponseModel
from sqlmodel import col, func, select
from cbt_service.core.permissions import P
from cbt_service.dependencies import require_candidate_or, require_permission, require_staff
from cbt_service.schemas.attempt_schemas import BatchSaveRequest, BatchSaveResult
from redis.asyncio import Redis

from cbt_service.services.live import buffer as answer_buffer
from cbt_service.services.live import cache as live_cache
from cbt_service.services.live.runtime import live_redis, start_wait_seconds

log = logging.getLogger(__name__)
# Answers this close to the deadline go to the database, where late answers are judged exactly.
DEADLINE_SLACK_SECONDS: float = 3.0

router = APIRouter(prefix="/attempts", tags=["attempts"])



''' START ATTEMPT 🚀 '''
@router.post("", response_model=AttemptRead)
async def start_attempt(
    payload: StartAttemptRequest,
    session: SessionDep,
    current_user: CurrentUser = Depends(get_current_user),
) -> AttemptRead:
    """Student starts an exam attempt (or resumes the one under way).
    Starting anew needs the organisation's plan to be running; resuming never
    does, so an exam already under way is never cut off."""
    resuming: bool = await run_in_threadpool(
        AttemptService.has_running_attempt, session, payload.exam_id, current_user.id,
    )
    if not resuming:
        await release_connection(session)       # don't hold a DB connection while asking auth
        wait = await start_wait_seconds(payload.exam_id)
        if wait:
            # The waiting room: too many starting this second. The exam clock only
            # starts once the questions load, so waiting costs no exam time.
            raise HTTPException(
                status_code=429, detail="Lots of candidates are starting. You'll be in shortly.",
                headers={"Retry-After": str(wait)},
            )
        allowed, reason = await AuthClient(redis_client).exam_starts_allowed(current_user.org_id)
        if not allowed:
            raise HTTPException(status_code=403, detail=reason or "New exams can't be started right now.")
    attempt = await run_in_threadpool(
        AttemptService.start, session=session, payload=payload,
        student_id=current_user.id, org_id=current_user.org_id,
    )
    return await run_in_threadpool(AttemptService._to_attempt_read, session, attempt, True)


''' GET ATTEMPT 🔍 '''
@router.get("/{attempt_id}", response_model=AttemptRead)
def get_attempt(
    attempt_id: UUID,
    session: SessionDep,
    current_user: CurrentUser = Depends(get_current_user),
):
    attempt, exam = AttemptService.get_attempt_with_exam(session, attempt_id, current_user.id)
    return AttemptService._to_attempt_read(session, attempt, for_student=True, exam=exam)


''' SAVE RESPONSE 💾 '''
@router.post("/{attempt_id}/responses", response_model=ResponseRead)
def save_response(
    attempt_id: UUID,
    payload: SaveResponseRequest,
    session: SessionDep,
    current_user: CurrentUser = Depends(get_current_user),
):
    """
    Autosave a student's answer. Call on every answer change. After time is
    up, an answer delayed by the connection gets 202 and is kept for staff to
    review (it doesn't change the score).
    """
    response = AttemptService.save_response(
        session=session,
        attempt_id=attempt_id,
        payload=payload,
        student_id=current_user.id,
    )
    if isinstance(response, LateResponseModel):
        return JSONResponse(status_code=202, content=LateSaveRead().model_dump())
    return ResponseRead.model_validate(response, from_attributes=True)


''' GET RESPONSES 📋 '''
@router.get("/{attempt_id}/responses", response_model=list[ResponseRead])
def get_responses(
    attempt_id: UUID,
    session: SessionDep,
    current_user: CurrentUser = Depends(get_current_user),
):
    return AttemptService.responses_for_student(session, attempt_id, current_user.id, with_buffered=True)


''' REVIEW MY ANSWERS (STUDENT) 🔎 '''
@router.get("/{attempt_id}/review", response_model=AttemptReviewRead)
def review_attempt(
    attempt_id: UUID,
    session: SessionDep,
    current_user: CurrentUser = Depends(get_current_user),
) -> AttemptReviewRead:
    """The candidate's own answers to a finished attempt, if the exam allows review."""
    return AttemptService.review_for_student(session, attempt_id, current_user.id)


''' SUBMIT ATTEMPT ✅ '''
@router.post("/{attempt_id}/submit", response_model=AttemptRead)
def submit_attempt(
    attempt_id: UUID,
    session: SessionDep,
    current_user: CurrentUser = Depends(get_current_user),
    pass_mark: float | None = None,
):
    """
    Submit the attempt and trigger auto-scoring.
    item_bank dict would be fetched from item bank service in production.
    For now accepts it as empty — extend with AuthClient pattern.
    """
    
    attempt = AttemptService.submit(
        session=session,
        attempt_id=attempt_id,
        student_id=current_user.id,
        pass_mark=pass_mark,
    )
    # return AttemptRead.model_validate(attempt, from_attributes=True)
    return AttemptService._to_attempt_read(session, attempt, for_student=True)


''' MANUAL REVIEW ✍️ '''
@router.post("/responses/{response_id}/review", response_model=ReviewResult)
def manual_review(
    response_id: UUID,
    payload: ManualReviewRequest,
    session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.RESULTS_MARK)),
) -> ReviewResult:
    """
    Mark (or re-mark) one answer: 0 to the question's marks. The attempt's
    score, percentage and pass/fail are recalculated straight away.
    """
    response = AttemptService.manual_review(
        session=session,
        response_id=response_id,
        payload=payload,
        reviewer_id=current_user.id,
        current_user=current_user,
    )
    attempt = AttemptService.attempt_of(session, response)
    pending: int = int(session.exec(
        select(func.count()).select_from(ResponseModel).where(
            ResponseModel.attempt_id == response.attempt_id, col(ResponseModel.marks_awarded).is_(None),
        )
    ).one())
    return ReviewResult.model_validate({
        **ResponseRead.model_validate(response, from_attributes=True).model_dump(),
        "attempt_final_score": attempt.final_score if attempt else None,
        "attempt_percentage": attempt.percentage if attempt else None,
        "attempt_passed": attempt.passed if attempt else None,
        "attempt_pending": pending,
    })




''' GET EXAM CONTENT FOR ATTEMPT 📄 '''
@router.get("/{attempt_id}/exam", response_model=AttemptExamRead)
def get_attempt_exam(
    attempt_id: UUID,
    session: SessionDep,
    current_user: CurrentUser = Depends(get_current_user),
):
    """Returns exam structure for an in-progress attempt. No answer keys."""
    return AttemptService.get_exam_content(session, attempt_id, current_user.id)




# ''' COHORT ATTEMPTS 📊 '''
# @router.get("/exams/{exam_id}/cohorts/{cohort_id}/attempts", response_model=AttemptPage | list[CohortAttemptSummary])
# def get_cohort_attempts(
#     exam_id: UUID,
#     cohort_id: UUID,
#     session: SessionDep,
#     current_user: CurrentUser = Depends(TeacherOrAbove),
# ):
#     return AttemptService.get_cohort_attempts(session, exam_id, cohort_id, current_user)

async def _with_names(summaries: list[CohortAttemptSummary], org_id: UUID) -> list[CohortAttemptSummary]:
    if not summaries:
        return summaries
    users: dict[str, UserSummary] = await AuthClient(redis_client).get_users_bulk(
        [s.student_id for s in summaries], org_id=org_id,
    )
    enriched: list[CohortAttemptSummary] = []
    for s in summaries:
        user: UserSummary | None = users.get(str(s.student_id))
        name: str | None = f"{user.firstname} {user.lastname}".strip() if user else None
        enriched.append(s.model_copy(update={"student_name": name}))
    return enriched


''' COHORT ATTEMPTS 📊 '''
@router.get("/exams/{exam_id}/cohorts/{cohort_id}/attempts", response_model=AttemptPage | list[CohortAttemptSummary])
async def get_cohort_attempts(
    exam_id: UUID,
    cohort_id: UUID,
    session: SessionDep,
    page: int | None = Query(default=None, ge=1, description="Page number (with stats over all attempts); leave out for the full list"),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    current_user: CurrentUser = Depends(require_permission(P.RESULTS_VIEW)),
) -> AttemptPage | list[CohortAttemptSummary]:
    if page is not None:
        result: AttemptPage = await run_in_threadpool(
            AttemptService.attempts_page, session, exam_id, cohort_id, current_user, page, page_size,
        )
        await release_connection(session)
        result.items = await _with_names(result.items, current_user.org_id)
        return result
    summaries: list[CohortAttemptSummary] = await run_in_threadpool(
        AttemptService.get_cohort_attempts, session, exam_id, cohort_id, current_user,
    )
    # Done with the DB before waiting on the auth service.
    await release_connection(session)
    return await _with_names(summaries, current_user.org_id)


''' INDIVIDUALLY ASSIGNED ATTEMPTS 📊 '''
@router.get("/exams/{exam_id}/individual/attempts", response_model=AttemptPage | list[CohortAttemptSummary])
async def get_individual_attempts(
    exam_id: UUID,
    session: SessionDep,
    page: int | None = Query(default=None, ge=1, description="Page number (with stats over all attempts); leave out for the full list"),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    current_user: CurrentUser = Depends(require_permission(P.RESULTS_VIEW)),
) -> AttemptPage | list[CohortAttemptSummary]:
    """Attempts by students assigned to the exam one by one (not through a cohort)."""
    if page is not None:
        result: AttemptPage = await run_in_threadpool(
            AttemptService.attempts_page, session, exam_id, None, current_user, page, page_size,
        )
        await release_connection(session)
        result.items = await _with_names(result.items, current_user.org_id)
        return result
    summaries: list[CohortAttemptSummary] = await run_in_threadpool(
        AttemptService.get_cohort_attempts, session, exam_id, None, current_user,
    )
    await release_connection(session)
    return await _with_names(summaries, current_user.org_id)


''' DECIDE ON A LATE ANSWER (STAFF) ⏱️ '''
@router.post("/late-answers/{late_id}/decision", response_model=AttemptDetailRead)
def decide_late_answer(
    late_id: UUID,
    payload: LateAnswerDecision,
    session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.RESULTS_MARK)),
) -> AttemptDetailRead:
    """Accept (replaces the saved answer and re-scores) or reject an answer that arrived after time ran out."""
    return AttemptService.decide_late_answer(session, late_id, payload.accept, current_user)


''' ATTEMPT DETAIL (STAFF VIEW) 🔍 '''
@router.get("/{attempt_id}/detail", response_model=AttemptDetailRead)
def get_attempt_detail(
    attempt_id: UUID,
    session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.RESULTS_VIEW)),
):
    return AttemptService.get_attempt_detail_for_staff(session, attempt_id, current_user)



''' RESET/RESCHEDULE ATTEMPT 🔄 '''
@router.post("/{attempt_id}/reset", response_model=AttemptRead)
def reset_attempt(
    attempt_id: UUID,
    payload: ResetAttemptRequest,
    session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.ATTEMPTS_RESET)),
) -> AttemptRead:
    attempt = AttemptService.reset_attempt(session, attempt_id, payload, current_user)
    exam = session.get(ExamModel, attempt.exam_id)
    return AttemptService._to_attempt_read_new(attempt, exam)



''' GIVE EXTRA TIME ⏱️ '''
@router.post("/extra-time/preview", response_model=ExtraTimePreview)
def preview_extra_time(
    payload: ExtraTimeScope,
    session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.ATTEMPTS_EXTRA_TIME)),
) -> ExtraTimePreview:
    """How many attempts extra time would reach, before giving it."""
    return AttemptService.preview_extra_time(session, payload, current_user)


@router.post("/extra-time", response_model=ExtraTimeSummary)
def give_extra_time(
    payload: ExtraTimeRequest,
    session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.ATTEMPTS_EXTRA_TIME)),
) -> ExtraTimeSummary:
    """Add time to the attempts listed, or to everyone sitting an exam (or one
    group of it), keeping their answers. Attempts that ran out of time reopen,
    with the time counted from when the candidate is back."""
    return AttemptService.give_extra_time(session, payload, current_user)



''' ATTEMPT STATUS (HEARTBEAT) 💓 '''
@router.get("/{attempt_id}/status", response_model=AttemptStatusRead)
async def get_attempt_status(
    attempt_id: UUID,
    session: SessionDep,
    current_user: CurrentUser = Depends(require_candidate_or(P.RESULTS_VIEW)),
) -> AttemptStatusRead:
    """Lightweight poll: status, time left, and violation count. Enforces expiry.
    Answered from Redis when it can be; the database is used when the cached
    copy is missing or stale, when time has run out, or when Redis fails."""
    redis = live_redis()
    before: tuple[str | None, str | None] | None = None
    if redis is not None:
        try:
            cached = await live_cache.read_attempt(redis, attempt_id)
            now = live_cache.now()
            if cached is not None and cached.student_id == str(current_user.id) and not cached.expired(now):
                return AttemptStatusRead(
                    status=cached.status,  # type: ignore[arg-type]
                    remaining_seconds=cached.remaining(now), clock_started=cached.clock_started,
                    violation_count=cached.violations, max_violations=cached.max_violations,
                    server_time=datetime.now(timezone.utc),
                )
            before = await live_cache.versions_before_load(redis, attempt_id)
        except Exception:
            log.warning("Status cache unavailable; using the database", exc_info=True)
            redis = None
    read, live = await run_in_threadpool(AttemptService.status_and_live, session, attempt_id, current_user.id, "")
    if redis is not None and before is not None:
        await release_connection(session)
        try:
            ver = await live_cache.version_after_load(redis, live.exam_id, before)
            await live_cache.store_attempt(redis, replace(live, version=ver))
        except Exception:
            log.warning("Couldn't cache attempt state", exc_info=True)
    return read


''' SAVE ANSWERS (BATCH) 💾 '''
@router.post("/{attempt_id}/responses/batch", response_model=BatchSaveResult)
async def save_responses_batch(
    attempt_id: UUID,
    payload: BatchSaveRequest,
    session: SessionDep,
    current_user: CurrentUser = Depends(get_current_user),
) -> BatchSaveResult:
    """
    Save the answers changed since the last save, in one request. While the
    attempt is open they're buffered in Redis and written to the database within
    seconds (submitting writes them first). Close to or after the deadline, or
    when Redis fails, they go straight to the database, where late answers are
    kept for staff to review exactly as single saves are.
    """
    redis = live_redis()
    if redis is not None:
        try:
            result = await _buffer_answers(redis, session, attempt_id, payload, current_user)
            if result is not None:
                return result
        except HTTPException:
            raise
        except Exception:
            log.warning("Answer buffer unavailable; saving to the database", exc_info=True)
    return await run_in_threadpool(
        AttemptService.save_responses_batch, session, attempt_id, current_user.id, payload.answers,
    )


async def _buffer_answers(
    redis: Redis, session: SessionDep, attempt_id: UUID, payload: BatchSaveRequest,
    current_user: CurrentUser,
) -> BatchSaveResult | None:
    """Buffer the answers; None when this save must go to the database instead."""
    live = await live_cache.read_attempt(redis, attempt_id)
    if live is None:
        before = await live_cache.versions_before_load(redis, attempt_id)
        _, live = await run_in_threadpool(AttemptService.status_and_live, session, attempt_id, current_user.id, "")
        await release_connection(session)
        live = replace(live, version=await live_cache.version_after_load(redis, live.exam_id, before))
        await live_cache.store_attempt(redis, live)
    if live.student_id != str(current_user.id):
        raise HTTPException(status_code=404, detail="Attempt not found.")
    if not live.open or live.expired(live_cache.now(), slack=DEADLINE_SLACK_SECONDS):
        return None
    exam_ver = await live_cache.exam_version(redis, live.exam_id)
    items = await live_cache.read_exam_items(redis, live.exam_id, exam_ver)
    if items is None:
        items = await run_in_threadpool(AttemptService.exam_item_map, session, UUID(live.exam_id))
        await release_connection(session)
        await live_cache.store_exam_items(redis, live.exam_id, exam_ver, items)
    at = answer_buffer.now_ms()
    latest = {str(a.item_id): a for a in payload.answers}          # last one per question wins
    entries: list[answer_buffer.Entry] = [
        {
            "item_id": item_id, "exam_item_id": items[item_id], "answer": a.answer,
            "time_spent_seconds": a.time_spent_seconds, "is_flagged": a.is_flagged, "at": at, "gen": live.gen,
        }
        for item_id, a in latest.items() if item_id in items
    ]
    if entries:
        await answer_buffer.put(redis, attempt_id, entries)
    return BatchSaveResult(
        saved=len(entries), rejected=[UUID(i) for i in latest if i not in items],
        status=live.status,  # type: ignore[arg-type]
    )


@router.get("/{exam_id}/result/export")
async def export_exam_attempts_to_excel(
    exam_id: UUID,
    session: SessionDep,
    ctx: CurrentUser = Depends(require_permission(P.RESULTS_EXPORT)),
):
    """Download all attempts for an exam as an Excel workbook."""

    org_id = ctx.org_id

    # Load data with synchronous database operations.
    export_data = await run_in_threadpool(
        AttemptService.load_exam_export_data,
        session,
        exam_id,
        org_id,
        ctx,
    )
    # DB work done: free the connection before the auth-service call
    # and the workbook build.
    await release_connection(session)

    # Fetch student profiles in one request to the auth service.
    auth_client = AuthClient(redis_client)
    
    users_by_id = await auth_client.get_users_bulk(
        user_ids=[
            attempt.student_id
            for attempt in export_data.attempts
        ],
        org_id=org_id,
    )

    # Workbook generation can also run outside the event loop.
    output = await run_in_threadpool(
        build_exam_attempts_workbook,
        export_data,
        users_by_id,
    )

    filename = f"exam-{exam_id}-attempts.xlsx"

    return StreamingResponse(
        output,
        media_type=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": (
                f'attachment; filename="{filename}"'
            ),
        },
    )