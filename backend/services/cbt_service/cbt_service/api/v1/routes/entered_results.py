"""Results staff enter by hand for transcripts: past term results (schools) and
outside results (other organisations), one at a time or from a spreadsheet."""
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from cbt_service.api.v1.routes.report_cards import _client, xlsx_response
from cbt_service.core.permissions import P
from cbt_service.database.database import SessionDep, release_connection
from cbt_service.dependencies import require_permission
from cbt_service.schemas.current_user import CurrentUser
from cbt_service.schemas.report_card_schemas import (
    EnteredResultIn, EnteredResultRead, PastResultIn, PastResultRead, UploadPreview,
)
from cbt_service.services.entered_results_service import EnteredResultsService
from cbt_service.services.item.bulk_upload_service import read_upload_within_limit
from cbt_service.services.report_cards.spreadsheets import (
    SheetError, entered_results_template, past_results_template, read_entered_results, read_past_results,
)

router = APIRouter(tags=["transcripts"])

VIEW = Depends(require_permission(P.TRANSCRIPTS_VIEW))
EDIT = Depends(require_permission(P.TRANSCRIPTS_ISSUE))


async def _student_of_org(student_id: UUID, org_id: UUID) -> None:
    """The student must be one of this organisation's students."""
    found = await _client().filter_student_ids([student_id], org_id, include_pending=True)
    if student_id not in found:
        raise HTTPException(status_code=404, detail="Student not found.")


# ------------------------------------------------------------ past term results (schools)

@router.get("/students/{student_id}/past-results", response_model=list[PastResultRead])
def list_past(student_id: UUID, session: SessionDep, user: CurrentUser = VIEW) -> list[PastResultRead]:
    return [EnteredResultsService.past_read(r) for r in EnteredResultsService.past_for(session, user.org_id, student_id)]


@router.post("/students/{student_id}/past-results", response_model=PastResultRead, status_code=201)
async def add_past(
    student_id: UUID, payload: PastResultIn, session: SessionDep, user: CurrentUser = EDIT,
) -> PastResultRead:
    await _student_of_org(student_id, user.org_id)
    row = await run_in_threadpool(EnteredResultsService.save_past, session, user.org_id, student_id, payload, user.id)
    return EnteredResultsService.past_read(row)


@router.put("/past-results/{result_id}", response_model=PastResultRead)
def edit_past(result_id: UUID, payload: PastResultIn, session: SessionDep, user: CurrentUser = EDIT) -> PastResultRead:
    row = EnteredResultsService.save_past(session, user.org_id, user.id, payload, user.id, result_id)
    return EnteredResultsService.past_read(row)


@router.delete("/past-results/{result_id}", status_code=204)
def delete_past(result_id: UUID, session: SessionDep, user: CurrentUser = EDIT) -> None:
    EnteredResultsService.delete_past(session, user.org_id, result_id)


@router.get("/past-results/template")
def past_template(user: CurrentUser = VIEW) -> Response:
    return xlsx_response(past_results_template(), "Past results template")


@router.post("/past-results/upload", response_model=UploadPreview)
async def upload_past(
    session: SessionDep, apply: bool = False, file: UploadFile = File(...), user: CurrentUser = EDIT,
) -> UploadPreview:
    """Check a past-results spreadsheet (apply=false), or save it (apply=true).
    A term already entered for a student is replaced."""
    data = await read_upload_within_limit(file)
    try:
        rows, read, problems = await run_in_threadpool(read_past_results, data)
    except SheetError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await release_connection(session)
    matches = await _client().students_by_number(user.org_id, [r.number for r in rows])
    return await run_in_threadpool(
        EnteredResultsService.apply_past_upload, session, user.org_id, rows, read, problems, matches, user.id, apply,
    )


# ------------------------------------------------------------ outside results (other organisations)

@router.get("/students/{student_id}/entered-results", response_model=list[EnteredResultRead])
def list_entered(student_id: UUID, session: SessionDep, user: CurrentUser = VIEW) -> list[EnteredResultRead]:
    return [
        EnteredResultsService.entered_read(r) for r in EnteredResultsService.entered_for(session, user.org_id, student_id)
    ]


@router.post("/students/{student_id}/entered-results", response_model=EnteredResultRead, status_code=201)
async def add_entered(
    student_id: UUID, payload: EnteredResultIn, session: SessionDep, user: CurrentUser = EDIT,
) -> EnteredResultRead:
    await _student_of_org(student_id, user.org_id)
    row = await run_in_threadpool(EnteredResultsService.save_entered, session, user.org_id, student_id, payload, user.id)
    return EnteredResultsService.entered_read(row)


@router.put("/entered-results/{result_id}", response_model=EnteredResultRead)
def edit_entered(
    result_id: UUID, payload: EnteredResultIn, session: SessionDep, user: CurrentUser = EDIT,
) -> EnteredResultRead:
    row = EnteredResultsService.save_entered(session, user.org_id, user.id, payload, user.id, result_id)
    return EnteredResultsService.entered_read(row)


@router.delete("/entered-results/{result_id}", status_code=204)
def delete_entered(result_id: UUID, session: SessionDep, user: CurrentUser = EDIT) -> None:
    EnteredResultsService.delete_entered(session, user.org_id, result_id)


@router.get("/entered-results/template")
def entered_template(user: CurrentUser = VIEW) -> Response:
    return xlsx_response(entered_results_template(), "Results template")


@router.post("/entered-results/upload", response_model=UploadPreview)
async def upload_entered(
    session: SessionDep, apply: bool = False, file: UploadFile = File(...), user: CurrentUser = EDIT,
) -> UploadPreview:
    data = await read_upload_within_limit(file)
    try:
        rows, read, problems = await run_in_threadpool(read_entered_results, data)
    except SheetError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await release_connection(session)
    matches = await _client().students_by_number(user.org_id, [r.number for r in rows])
    return await run_in_threadpool(
        EnteredResultsService.apply_entered_upload, session, user.org_id, rows, read, problems, matches, user.id, apply,
    )
