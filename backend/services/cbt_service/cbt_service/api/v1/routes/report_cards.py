"""Term report cards: settings, an exam's column, score sheets, the broadsheet,
comments, approval and publishing, a student's own cards, and public verify."""
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from cbt_service.api.v1.routes.certificates import _within_limit, unlock_allowed, unlock_failed
from cbt_service.clients.auth_client import AuthClient, CohortRef
from cbt_service.core.permissions import P
from cbt_service.core.redis import redis_client as redis_module
from cbt_service.services import notifications
from cbt_service.database.database import SessionDep, release_connection
from cbt_service.database.models.report_card import BATCH_PUBLISHED, ReportBatch, ReportCard
from cbt_service.dependencies import get_current_user, require_permission, require_staff
from cbt_service.schemas.current_user import CurrentUser
from cbt_service.schemas.report_card_schemas import (
    BatchRead, Broadsheet, ClassRow, CommentsUpdate, EnsureBatch, ExamReportLinkRead, ExamReportLinkUpdate,
    MyReportCard, NoteRequest, PublicReportCard, ReportCardDoc, ReportCardSummary, ReportSettingsRead, ReportSettingsUpdate,
    UnlockRequest,
    ScoreSheetRead, ScoreSheetUpdate, ScoreUploadPreview, TranscriptSettingsUpdate, WithholdRequest, CardOrg,
)
from cbt_service.services.certificates.codes import BadCode, normalise, same_access_code
from cbt_service.services.item.bulk_upload_service import read_upload_within_limit
from cbt_service.services.report_cards.spreadsheets import (
    XLSX_MEDIA_TYPE, SheetError, read_score_sheet, score_sheet_template,
)
from cbt_service.services.report_card_service import (
    Access, Person, ReportCardService, access_for, needs_cohort_lookup,
)

router = APIRouter(tags=["report-cards"])


def _client() -> AuthClient:
    return AuthClient(redis_module.redis_client)


async def people_of(student_ids: list[UUID], org_id: UUID) -> dict[UUID, Person]:
    if not student_ids:
        return {}
    users = await _client().get_users_bulk(student_ids, org_id)
    return {
        UUID(key): Person(name=f"{u.firstname} {u.lastname}".strip(), admission_no=u.institution_id)
        for key, u in users.items()
    }


async def org_of(org_id: UUID) -> tuple[CardOrg, str | None]:
    profile = await _client().org_profile(org_id)
    return CardOrg(name=profile.get("name") or "", logo_url=profile.get("logo_url")), profile.get("organization_type")


async def access_of(session: SessionDep, user: CurrentUser) -> Access:
    if user.is_candidate or not user.can(P.REPORT_CARDS_VIEW):
        raise HTTPException(status_code=403, detail="Insufficient permissions.")
    mine: set[UUID] = await _client().staff_cohort_ids(user.id, user.org_id) if needs_cohort_lookup(user) else set()
    return await run_in_threadpool(access_for, session, user, mine)


async def class_of(session: SessionDep, batch: ReportBatch) -> list[UUID]:
    await release_connection(session)
    members = await _client().cohort_members(batch.cohort_id, batch.org_id)
    return await run_in_threadpool(ReportCardService.class_student_ids, session, batch, members)


async def _batch_ctx(session: SessionDep, batch_id: UUID, user: CurrentUser) -> tuple[ReportBatch, Access, list[UUID]]:
    batch = await run_in_threadpool(ReportCardService.batch, session, batch_id, user.org_id)
    access = await access_of(session, user)
    if not (access.sees_class(batch.cohort_id) or access.enter_all or access.enter_assigned or access.comments_on(batch.cohort_id)):
        raise HTTPException(status_code=403, detail="Insufficient permissions.")
    ids = await class_of(session, batch)
    return batch, access, ids


async def _read(session: SessionDep, batch_id: UUID, org_id: UUID, access: Access, ids: list[UUID]) -> BatchRead:
    fresh = await run_in_threadpool(ReportCardService.batch, session, batch_id, org_id)
    return await run_in_threadpool(ReportCardService.batch_read, session, fresh, access, ids)


# ------------------------------------------------------------ settings

@router.get("/report-settings", response_model=ReportSettingsRead)
async def get_report_settings(session: SessionDep, user: CurrentUser = Depends(require_staff())) -> ReportSettingsRead:
    row = await run_in_threadpool(ReportCardService.settings_row, session, user.org_id)
    await release_connection(session)
    _, org_type = await org_of(user.org_id)
    return ReportCardService.settings_read(row, org_type)


@router.put("/report-settings", response_model=ReportSettingsRead)
async def update_report_settings(
    payload: ReportSettingsUpdate, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_SETTINGS)),
) -> ReportSettingsRead:
    row = await run_in_threadpool(ReportCardService.update_settings, session, user.org_id, payload, user.id)
    await release_connection(session)
    _, org_type = await org_of(user.org_id)
    return ReportCardService.settings_read(row, org_type)


@router.put("/transcript-settings", response_model=ReportSettingsRead)
async def update_transcript_settings(
    payload: TranscriptSettingsUpdate, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.TRANSCRIPTS_SETTINGS)),
) -> ReportSettingsRead:
    row = await run_in_threadpool(ReportCardService.update_transcript_settings, session, user.org_id, payload, user.id)
    await release_connection(session)
    _, org_type = await org_of(user.org_id)
    return ReportCardService.settings_read(row, org_type)


# ------------------------------------------------------------ an exam's report card column

@router.get("/exams/{exam_id}/report-link", response_model=ExamReportLinkRead)
def get_report_link(exam_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_staff())) -> ExamReportLinkRead:
    return ReportCardService.link_read(session, exam_id, user)


@router.put("/exams/{exam_id}/report-link", response_model=ExamReportLinkRead)
def update_report_link(
    exam_id: UUID, payload: ExamReportLinkUpdate, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.EXAMS_EDIT, P.REPORT_CARDS_ENTER_SCORES)),
) -> ExamReportLinkRead:
    term = payload.term_id if "term_id" in payload.model_fields_set else None
    return ReportCardService.link_update(session, exam_id, payload.component_key, user, term)


# ------------------------------------------------------------ classes

@router.get("/report-cards/classes", response_model=list[ClassRow])
async def list_classes(
    term_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_VIEW)),
) -> list[ClassRow]:
    """Every class for a term, with where its report cards are."""
    access = await access_of(session, user)
    await release_connection(session)
    cohorts = await _client().org_cohorts(user.org_id)
    return await run_in_threadpool(ReportCardService.class_rows, session, user.org_id, term_id, cohorts, access)


@router.post("/report-cards/batches", response_model=BatchRead)
async def open_class(
    payload: EnsureBatch, session: SessionDep, user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_VIEW)),
) -> BatchRead:
    """A class's report cards for a term (started the first time it's opened)."""
    access = await access_of(session, user)
    await release_connection(session)
    cohorts = await _client().org_cohorts(user.org_id)
    cohort: CohortRef | None = next((c for c in cohorts if c.id == payload.cohort_id), None)
    if cohort is None:
        raise HTTPException(status_code=404, detail="Class not found.")
    if not (access.sees_class(cohort.id) or access.enter_all or access.enter_assigned or access.comments_on(cohort.id)):
        raise HTTPException(status_code=403, detail="Insufficient permissions.")
    batch = await run_in_threadpool(ReportCardService.ensure_batch, session, user.org_id, payload.term_id, cohort)
    batch_id = batch.id
    ids = await class_of(session, batch)
    return await _read(session, batch_id, user.org_id, access, ids)


@router.get("/report-cards/batches/{batch_id}", response_model=BatchRead)
async def get_batch(
    batch_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_VIEW)),
) -> BatchRead:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    return await _read(session, batch_id, user.org_id, access, ids)


@router.get("/report-cards/batches/{batch_id}/sheet", response_model=ScoreSheetRead)
async def get_sheet(
    batch_id: UUID, subject_id: UUID, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_VIEW)),
) -> ScoreSheetRead:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    people = await people_of(ids, user.org_id)
    return await run_in_threadpool(ReportCardService.score_sheet, session, batch, subject_id, access, ids, people)


@router.put("/report-cards/batches/{batch_id}/sheet", response_model=ScoreSheetRead)
async def save_sheet(
    batch_id: UUID, subject_id: UUID, payload: ScoreSheetUpdate, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_ENTER_SCORES)),
) -> ScoreSheetRead:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    await run_in_threadpool(ReportCardService.save_sheet, session, batch, subject_id, payload, access, ids, user.id)
    await release_connection(session)
    people = await people_of(ids, user.org_id)
    return await run_in_threadpool(ReportCardService.score_sheet, session, batch, subject_id, access, ids, people)


def xlsx_response(data: bytes, filename: str) -> Response:
    safe = "".join(ch if ch.isalnum() or ch in " -_." else "_" for ch in filename).strip() or "sheet"
    return Response(
        content=data, media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{safe}.xlsx"'},
    )


@router.get("/report-cards/batches/{batch_id}/sheet/template")
async def sheet_template(
    batch_id: UUID, subject_id: UUID, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_VIEW)),
) -> Response:
    """The score sheet as a spreadsheet: the class list, with any marks already in."""
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    people = await people_of(ids, user.org_id)
    sheet = await run_in_threadpool(ReportCardService.score_sheet, session, batch, subject_id, access, ids, people)
    return xlsx_response(score_sheet_template(sheet), f"{batch.cohort_name} {sheet.subject_name} scores")


@router.post("/report-cards/batches/{batch_id}/sheet/upload", response_model=ScoreUploadPreview)
async def sheet_upload(
    batch_id: UUID, subject_id: UUID, session: SessionDep, file: UploadFile = File(...),
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_ENTER_SCORES)),
) -> ScoreUploadPreview:
    """Read a filled-in score sheet and say what it would save. Nothing is saved:
    the page shows the marks, then saves them like typed ones."""
    data = await read_upload_within_limit(file)
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    people = await people_of(ids, user.org_id)
    sheet = await run_in_threadpool(ReportCardService.score_sheet, session, batch, subject_id, access, ids, people)
    if not sheet.editable:
        raise HTTPException(status_code=409, detail="This score sheet can't be changed now.")
    try:
        entries, matched, from_juwazi, problems = await run_in_threadpool(read_score_sheet, data, sheet)
    except SheetError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return ScoreUploadPreview(entries=entries, matched=matched, from_juwazi=from_juwazi, problems=problems)


@router.get("/report-cards/batches/{batch_id}/broadsheet", response_model=Broadsheet)
async def get_broadsheet(
    batch_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_VIEW)),
) -> Broadsheet:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    people = await people_of(ids, user.org_id)
    return await run_in_threadpool(ReportCardService.broadsheet, session, batch, access, ids, people)


@router.get("/report-cards/batches/{batch_id}/cards/{student_id}", response_model=ReportCardDoc)
async def preview_card(
    batch_id: UUID, student_id: UUID, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_VIEW)),
) -> ReportCardDoc:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    people = await people_of([student_id], user.org_id)
    org, _ = await org_of(user.org_id)
    person = people.get(student_id, Person(name="Unknown"))
    return await run_in_threadpool(ReportCardService.preview, session, batch, student_id, access, ids, person, org)


@router.put("/report-cards/batches/{batch_id}/comments", response_model=Broadsheet)
async def save_comments(
    batch_id: UUID, payload: CommentsUpdate, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_COMMENT, P.REPORT_CARDS_APPROVE)),
) -> Broadsheet:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    await run_in_threadpool(ReportCardService.save_comments, session, batch, payload, access, ids)
    await release_connection(session)
    people = await people_of(ids, user.org_id)
    return await run_in_threadpool(ReportCardService.broadsheet, session, batch, access, ids, people)


async def _publish(session: SessionDep, batch_id: UUID, ids: list[UUID], user: CurrentUser, access: Access | None) -> None:
    await release_connection(session)
    people = await people_of(ids, user.org_id)
    org, _ = await org_of(user.org_id)

    newly: list[tuple[UUID, str, str, str | None, str]] = []

    def work() -> bool:
        fresh = ReportCardService.batch(session, batch_id, user.org_id)
        ReportCardService.publish(session, fresh, ids, people, org, user.id, check_access=access, newly=newly)
        settings = ReportCardService.settings_row(session, user.org_id)
        return settings.email_on_publish and settings.students_can_view

    if await run_in_threadpool(work) and newly:
        await release_connection(session)
        await notifications.send([
            notifications.report_card_published(sid, name, org.name, term, code, access_code)
            for sid, name, code, access_code, term in newly
        ])


@router.post("/report-cards/batches/{batch_id}/submit", response_model=BatchRead)
async def submit_batch(
    batch_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_COMMENT)),
) -> BatchRead:
    """Send the class for approval (approved straight away if the school doesn't require approval)."""
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    approved = await run_in_threadpool(ReportCardService.submit, session, batch, access, ids, user.id)
    settings = await run_in_threadpool(ReportCardService.settings_row, session, user.org_id)
    if approved and settings.publish_on_approval:
        await _publish(session, batch_id, ids, user, None)
    return await _read(session, batch_id, user.org_id, access, ids)


@router.post("/report-cards/batches/{batch_id}/approve", response_model=BatchRead)
async def approve_batch(
    batch_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_APPROVE)),
) -> BatchRead:
    """Approve the class; published straight away if the school chose that."""
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    await run_in_threadpool(ReportCardService.approve, session, batch, access, ids, user.id)
    settings = await run_in_threadpool(ReportCardService.settings_row, session, user.org_id)
    if settings.publish_on_approval:
        await _publish(session, batch_id, ids, user, None)
    return await _read(session, batch_id, user.org_id, access, ids)


@router.post("/report-cards/batches/{batch_id}/return", response_model=BatchRead)
async def return_batch(
    batch_id: UUID, payload: NoteRequest, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_APPROVE, P.REPORT_CARDS_PUBLISH)),
) -> BatchRead:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    await run_in_threadpool(ReportCardService.return_to_teacher, session, batch, access, payload.note)
    return await _read(session, batch_id, user.org_id, access, ids)


@router.post("/report-cards/batches/{batch_id}/publish", response_model=BatchRead)
async def publish_batch(
    batch_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_PUBLISH)),
) -> BatchRead:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    await _publish(session, batch_id, ids, user, access)
    return await _read(session, batch_id, user.org_id, access, ids)


@router.post("/report-cards/batches/{batch_id}/unpublish", response_model=BatchRead)
async def unpublish_batch(
    batch_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_PUBLISH)),
) -> BatchRead:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    await run_in_threadpool(ReportCardService.unpublish, session, batch, access)
    return await _read(session, batch_id, user.org_id, access, ids)


@router.post("/report-cards/batches/{batch_id}/withhold", response_model=Broadsheet)
async def withhold_card(
    batch_id: UUID, payload: WithholdRequest, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_PUBLISH)),
) -> Broadsheet:
    """Keep one student's card from them (e.g. outstanding fees). The reason is never shown to them."""
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    await run_in_threadpool(ReportCardService.withhold, session, batch, payload.student_id, payload.reason.strip(), access, ids)
    await release_connection(session)
    people = await people_of(ids, user.org_id)
    return await run_in_threadpool(ReportCardService.broadsheet, session, batch, access, ids, people)


@router.delete("/report-cards/batches/{batch_id}/withhold/{student_id}", response_model=Broadsheet)
async def release_card(
    batch_id: UUID, student_id: UUID, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.REPORT_CARDS_PUBLISH)),
) -> Broadsheet:
    batch, access, ids = await _batch_ctx(session, batch_id, user)
    await run_in_threadpool(ReportCardService.withhold, session, batch, student_id, None, access, ids)
    await release_connection(session)
    people = await people_of(ids, user.org_id)
    return await run_in_threadpool(ReportCardService.broadsheet, session, batch, access, ids, people)


# ------------------------------------------------------------ the student's own

@router.get("/me/report-cards", response_model=list[MyReportCard])
def my_report_cards(session: SessionDep, user: CurrentUser = Depends(get_current_user)) -> list[MyReportCard]:
    if not user.is_candidate:
        raise HTTPException(status_code=403, detail="Only students have report cards.")
    return ReportCardService.mine(session, user.id, user.org_id)


# ------------------------------------------------------------ public verify

async def _public_card(code: str, request: Request, session: SessionDep) -> tuple[ReportCard, ReportBatch] | None:
    if not await _within_limit(request):
        raise HTTPException(status_code=429, detail="Too many checks. Please wait a minute and try again.")
    try:
        kind, canonical = normalise(code)
    except BadCode as e:
        raise HTTPException(status_code=400, detail=str(e))
    found = await run_in_threadpool(ReportCardService.by_code, session, canonical) if kind == "R" else None
    if found is None:
        raise HTTPException(status_code=404, detail="No report card has this ID.")
    card, batch = found
    if batch.status != BATCH_PUBLISHED or card.withheld or not card.snapshot:
        return None
    return card, batch


def _summary(card: ReportCard) -> ReportCardSummary:
    doc = ReportCardDoc.model_validate(card.snapshot)
    return ReportCardSummary(
        code=card.code or "", holder_name=doc.student.name, org=doc.org, class_name=doc.class_name,
        term_name=doc.term_name, session_name=doc.session_name, average=doc.average, position=doc.position,
        class_size=doc.class_size, subjects=len(doc.subjects), published_at=doc.published_at,
    )


@router.get("/public/report-cards/{code}", response_model=PublicReportCard)
async def verify_report_card(code: str, request: Request, session: SessionDep) -> PublicReportCard:
    """Anyone with the ID sees who, which class and term, the average and position.
    Subject scores need the code printed under the QR (POST .../unlock)."""
    found = await _public_card(code, request, session)
    if found is None:
        return PublicReportCard(status="withdrawn", summary=None, card=None)
    return PublicReportCard(status="valid", summary=_summary(found[0]), card=None)


@router.post("/public/report-cards/{code}/unlock", response_model=PublicReportCard)
async def unlock_report_card(
    code: str, payload: UnlockRequest, request: Request, session: SessionDep,
) -> PublicReportCard:
    if not await unlock_allowed(request):
        raise HTTPException(status_code=429, detail="Too many wrong codes. Please wait 15 minutes and try again.")
    found = await _public_card(code, request, session)
    if found is None:
        return PublicReportCard(status="withdrawn", summary=None, card=None)
    card, _ = found
    if not same_access_code(payload.access_code, card.access_code):
        await unlock_failed(request)
        raise HTTPException(status_code=403, detail="That code doesn't match. It's printed under the QR code on the report card.")
    return PublicReportCard(status="valid", summary=_summary(card), card=ReportCardDoc.model_validate(card.snapshot))
