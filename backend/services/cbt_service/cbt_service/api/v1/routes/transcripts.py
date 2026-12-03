"""Transcripts: a candidate's requests (and paying the fee), the staff desk, and public verify."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from cbt_service.api.v1.routes.certificates import _within_limit, unlock_allowed, unlock_failed
from cbt_service.api.v1.routes.report_cards import _client, org_of, people_of
from cbt_service.core.permissions import P
from cbt_service.core.settings import settings as app_settings
from cbt_service.database.database import SessionDep, release_connection
from cbt_service.database.models.report_card import (
    TR_AWAITING_PAYMENT, TR_ISSUED, TR_PENDING, TR_REVOKED, TranscriptRequest,
)
from cbt_service.dependencies import get_current_user, require_permission
from cbt_service.schemas.current_user import CurrentUser
from cbt_service.schemas.report_card_schemas import (
    CheckoutRead, PublicTranscript, ReasonRequest, TranscriptDoc, TranscriptOptions, TranscriptPage,
    TranscriptRequestCreate, TranscriptRequestDetail, TranscriptRequestRead, UnlockRequest,
)
from cbt_service.services import notifications
from cbt_service.services.certificates.codes import BadCode, normalise, same_access_code
from cbt_service.services.report_card_service import Person, ReportCardService
from cbt_service.services.transcript_service import TranscriptService

router = APIRouter(tags=["transcripts"])

StaffStatus = Literal["open", "all", "awaiting_payment", "pending", "issued", "rejected", "cancelled", "revoked"]


def _candidate(user: CurrentUser) -> CurrentUser:
    if not user.is_candidate:
        raise HTTPException(status_code=403, detail="Only students request transcripts.")
    return user


async def _settle_payment(session: Session, req: TranscriptRequest) -> None:
    """If an online payment was started, ask whether it went through (safe to repeat)."""
    if req.status != TR_AWAITING_PAYMENT or not req.payment_reference:
        return
    state = await _client().confirm_payment(req.payment_reference)
    if (
        state is not None and state.status == "successful" and state.transcript_request_id == req.id
        and state.user_id == req.student_id and abs(state.amount - req.fee) < 0.005
        and state.currency.upper() == req.currency.upper()
    ):
        await run_in_threadpool(TranscriptService.mark_paid, session, req, reference=state.reference, staff_id=None)


async def _document(session: SessionDep, req: TranscriptRequest, preview: bool) -> TranscriptDoc | None:
    if req.snapshot and req.status in (TR_ISSUED, TR_REVOKED):
        return TranscriptDoc.model_validate(req.snapshot)
    if not preview:
        return None
    settings = await run_in_threadpool(ReportCardService.settings_row, session, req.org_id)
    await release_connection(session)
    people = await people_of([req.student_id], req.org_id)
    org, org_type = await org_of(req.org_id)
    source = ReportCardService.transcript_source(settings, org_type)
    person = people.get(req.student_id, Person(name=req.holder_name))
    return await run_in_threadpool(
        TranscriptService.build, session, req.org_id, req.student_id, source, req.from_year, req.to_year,
        person, org, None, None,
    )


def _years(req: TranscriptRequest) -> str:
    return str(req.from_year) if req.from_year == req.to_year else f"{req.from_year}–{req.to_year}"


def _issued_emails(req: TranscriptRequest, org_name: str, reissued: bool) -> list[notifications.Email]:
    """The transcript's link and access code go to the institution named on the request,
    or to the student's login email; a student sending it elsewhere is told it went."""
    assert req.code is not None
    to_institution: bool = req.recipient_type == "institution" and bool(req.recipient_email)
    out: list[notifications.Email] = [notifications.transcript_to_recipient(
        student_id=req.student_id, email=req.recipient_email if to_institution else None,
        recipient=req.recipient_name if to_institution else None, holder=req.holder_name, org=org_name,
        code=req.code, access_code=req.access_code, years=_years(req), reissued=reissued,
    )]
    printed: str = (
        f" Your {req.copies} printed cop{'y is' if req.copies == 1 else 'ies are'} ready to collect from {org_name}."
        if req.delivery == "printed" else ""
    )
    if to_institution:
        out.append(notifications.transcript_update(
            req.student_id, req.holder_name, org_name,
            "Transcript corrected and sent" if reissued else "Transcript sent",
            f"Your transcript ({_years(req)}, ID {req.code}) has been sent to {req.recipient_name} "
            f"at {req.recipient_email}.{printed}",
        ))
    elif printed:
        out.append(notifications.transcript_update(req.student_id, req.holder_name, org_name, "Printed copies ready", printed.strip()))
    return out


# ------------------------------------------------------------ the candidate's own

@router.get("/me/transcripts/options", response_model=TranscriptOptions)
async def transcript_options(session: SessionDep, user: CurrentUser = Depends(get_current_user)) -> TranscriptOptions:
    _candidate(user)
    org, org_type = await org_of(user.org_id)
    return await run_in_threadpool(TranscriptService.options, session, user.org_id, user.id, org.name, org_type)


@router.get("/me/transcripts", response_model=list[TranscriptRequestRead])
async def my_transcripts(session: SessionDep, user: CurrentUser = Depends(get_current_user)) -> list[TranscriptRequestRead]:
    _candidate(user)
    rows = await run_in_threadpool(TranscriptService.mine, session, user.id, user.org_id)
    for req in rows:
        await _settle_payment(session, req)
        await run_in_threadpool(TranscriptService.ensure_access_code, session, req)
    days = (await run_in_threadpool(ReportCardService.settings_row, session, user.org_id)).transcript_processing_days
    return [TranscriptService.read(r, processing_days=days) for r in rows]


@router.post("/me/transcripts", response_model=TranscriptRequestRead, status_code=201)
async def request_transcript(
    payload: TranscriptRequestCreate, session: SessionDep, user: CurrentUser = Depends(get_current_user),
) -> TranscriptRequestRead:
    _candidate(user)
    people = await people_of([user.id], user.org_id)
    name = people.get(user.id, Person(name="")).name
    req = await run_in_threadpool(TranscriptService.create, session, user.org_id, user.id, name, payload)
    return TranscriptService.read(req)


@router.get("/me/transcripts/{request_id}", response_model=TranscriptRequestDetail)
async def my_transcript(
    request_id: UUID, session: SessionDep, user: CurrentUser = Depends(get_current_user),
) -> TranscriptRequestDetail:
    _candidate(user)
    req = await run_in_threadpool(TranscriptService.own, session, request_id, user.id)
    await _settle_payment(session, req)
    await run_in_threadpool(TranscriptService.ensure_access_code, session, req)
    return TranscriptService.detail(req, await _document(session, req, preview=False))


@router.post("/me/transcripts/{request_id}/pay", response_model=CheckoutRead)
async def pay_for_transcript(
    request_id: UUID, session: SessionDep, user: CurrentUser = Depends(get_current_user),
) -> CheckoutRead:
    """Open the payment page for the fee. Juwazi collects it and pays the school."""
    _candidate(user)
    req = await run_in_threadpool(TranscriptService.own, session, request_id, user.id)
    await _settle_payment(session, req)
    if req.status != TR_AWAITING_PAYMENT:
        raise HTTPException(status_code=409, detail="This request doesn't need paying.")
    req_id, fee, currency, org_id = req.id, req.fee, req.currency, req.org_id
    await release_connection(session)
    org, _ = await org_of(org_id)
    reference, url = await _client().transcript_checkout(
        request_id=req_id, user_id=user.id, org_id=org_id, amount=fee, currency=currency,
        description=f"Transcript from {org.name or 'your school'}",
        redirect_url=f"{app_settings.FRONTEND_URL.rstrip('/')}/app/my-transcripts?request={req_id}",
    )

    def remember() -> None:
        fresh = TranscriptService.own(session, req_id, user.id)
        fresh.payment_reference = reference
        session.add(fresh)
        session.commit()

    await run_in_threadpool(remember)
    return CheckoutRead(checkout_url=url)


@router.post("/me/transcripts/{request_id}/cancel", response_model=TranscriptRequestRead)
async def cancel_transcript(
    request_id: UUID, session: SessionDep, user: CurrentUser = Depends(get_current_user),
) -> TranscriptRequestRead:
    _candidate(user)
    req = await run_in_threadpool(TranscriptService.own, session, request_id, user.id)
    await _settle_payment(session, req)
    await run_in_threadpool(TranscriptService.cancel, session, req)
    return TranscriptService.read(req)


# ------------------------------------------------------------ the staff desk

@router.get("/transcripts", response_model=TranscriptPage)
async def list_transcripts(
    session: SessionDep,
    status: StaffStatus = "open",
    q: Annotated[str, Query(max_length=100)] = "",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    user: CurrentUser = Depends(require_permission(P.TRANSCRIPTS_VIEW)),
) -> TranscriptPage:
    result = await run_in_threadpool(
        TranscriptService.page, session, user.org_id, status=status, q=q, page=page, page_size=page_size,
    )
    awaiting = [r.id for r in result.items if r.status == TR_AWAITING_PAYMENT]
    if awaiting:
        for rid in awaiting:
            req = await run_in_threadpool(TranscriptService.for_staff, session, rid, user.org_id)
            await _settle_payment(session, req)
        result = await run_in_threadpool(
            TranscriptService.page, session, user.org_id, status=status, q=q, page=page, page_size=page_size,
        )
    await release_connection(session)
    people = await people_of([r.student_id for r in result.items], user.org_id)
    for r in result.items:
        r.admission_no = people[r.student_id].admission_no if r.student_id in people else None
    return result


@router.get("/transcripts/{request_id}", response_model=TranscriptRequestDetail)
async def get_transcript(
    request_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.TRANSCRIPTS_VIEW)),
) -> TranscriptRequestDetail:
    """The request, with the transcript as it would be issued now (or as issued)."""
    req = await run_in_threadpool(TranscriptService.for_staff, session, request_id, user.org_id)
    await _settle_payment(session, req)
    await run_in_threadpool(TranscriptService.ensure_access_code, session, req)
    return TranscriptService.detail(req, await _document(session, req, preview=True))


@router.post("/transcripts/{request_id}/mark-paid", response_model=TranscriptRequestDetail)
async def mark_paid(
    request_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.TRANSCRIPTS_ISSUE)),
) -> TranscriptRequestDetail:
    """Record a fee paid at the school (cash or transfer to the school)."""
    req = await run_in_threadpool(TranscriptService.for_staff, session, request_id, user.org_id)
    await run_in_threadpool(TranscriptService.mark_paid, session, req, reference=None, staff_id=user.id)
    return TranscriptService.detail(req, await _document(session, req, preview=True))


@router.post("/transcripts/{request_id}/issue", response_model=TranscriptRequestDetail)
async def issue_transcript(
    request_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.TRANSCRIPTS_ISSUE)),
) -> TranscriptRequestDetail:
    req = await run_in_threadpool(TranscriptService.for_staff, session, request_id, user.org_id)
    await _settle_payment(session, req)
    if req.status == TR_AWAITING_PAYMENT:
        raise HTTPException(status_code=409, detail="This request hasn't been paid yet.")
    if req.status != TR_PENDING:
        raise HTTPException(status_code=409, detail="This request has already been decided.")
    settings = await run_in_threadpool(ReportCardService.settings_row, session, user.org_id)
    student_id = req.student_id
    await release_connection(session)
    people = await people_of([student_id], user.org_id)
    org, org_type = await org_of(user.org_id)
    source = ReportCardService.transcript_source(settings, org_type)

    def work() -> TranscriptRequest:
        fresh = TranscriptService.for_staff(session, request_id, user.org_id)
        return TranscriptService.issue(
            session, fresh, user.id, people.get(student_id, Person(name=fresh.holder_name)), org, source,
        )

    issued = await run_in_threadpool(work)
    out = TranscriptService.detail(issued, TranscriptDoc.model_validate(issued.snapshot))
    emails = _issued_emails(issued, org.name, reissued=False)
    await release_connection(session)
    await notifications.send(emails)
    return out


@router.post("/transcripts/{request_id}/reject", response_model=TranscriptRequestDetail)
async def reject_transcript(
    request_id: UUID, payload: ReasonRequest, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.TRANSCRIPTS_ISSUE)),
) -> TranscriptRequestDetail:
    req = await run_in_threadpool(TranscriptService.for_staff, session, request_id, user.org_id)
    await run_in_threadpool(TranscriptService.reject, session, req, user.id, payload.reason)
    out = TranscriptService.detail(req, None)
    await release_connection(session)
    org, _ = await org_of(user.org_id)
    await notifications.send([notifications.transcript_update(
        out.student_id, out.holder_name, org.name, "Transcript request declined",
        f"Your request for a transcript ({_years(req)}) was declined. Reason: {payload.reason.strip()}",
    )])
    return out


@router.post("/transcripts/{request_id}/revoke", response_model=TranscriptRequestDetail)
async def revoke_transcript(
    request_id: UUID, payload: ReasonRequest, session: SessionDep,
    user: CurrentUser = Depends(require_permission(P.TRANSCRIPTS_ISSUE)),
) -> TranscriptRequestDetail:
    req = await run_in_threadpool(TranscriptService.for_staff, session, request_id, user.org_id)
    await run_in_threadpool(TranscriptService.revoke, session, req, payload.reason)
    out = TranscriptService.detail(req, await _document(session, req, preview=False))
    await release_connection(session)
    org, _ = await org_of(user.org_id)
    await notifications.send([notifications.transcript_update(
        out.student_id, out.holder_name, org.name, "Transcript withdrawn",
        f"{org.name} has withdrawn your transcript {out.code}. Reason: {payload.reason.strip()}",
    )])
    return out


# ------------------------------------------------------------ public verify

async def _public_transcript(code: str, request: Request, session: SessionDep) -> TranscriptRequest:
    if not await _within_limit(request):
        raise HTTPException(status_code=429, detail="Too many checks. Please wait a minute and try again.")
    try:
        kind, canonical = normalise(code)
    except BadCode as e:
        raise HTTPException(status_code=400, detail=str(e))
    req = await run_in_threadpool(TranscriptService.by_code, session, canonical) if kind == "T" else None
    if req is None or not req.snapshot:
        raise HTTPException(status_code=404, detail="No transcript has this ID.")
    return req


def _public(req: TranscriptRequest, document: TranscriptDoc | None) -> PublicTranscript:
    return PublicTranscript(
        status="revoked" if req.status == TR_REVOKED else "valid", revoked_reason=req.revoked_reason,
        replaced_by_code=req.replaced_by_code, summary=TranscriptService.summary(req), document=document,
    )


@router.get("/public/transcripts/{code}", response_model=PublicTranscript)
async def verify_transcript(code: str, request: Request, session: SessionDep) -> PublicTranscript:
    """Anyone with the ID sees that the transcript is genuine, whose it is and what it covers.
    The grades need the access code sent with it (POST .../unlock)."""
    req = await _public_transcript(code, request, session)
    return _public(req, None)


@router.post("/public/transcripts/{code}/unlock", response_model=PublicTranscript)
async def unlock_transcript(
    code: str, payload: UnlockRequest, request: Request, session: SessionDep,
) -> PublicTranscript:
    if not await unlock_allowed(request):
        raise HTTPException(status_code=429, detail="Too many wrong codes. Please wait 15 minutes and try again.")
    req = await _public_transcript(code, request, session)
    if not same_access_code(payload.access_code, req.access_code):
        await unlock_failed(request)
        raise HTTPException(status_code=403, detail="That access code doesn't match. It was sent with the transcript.")
    return _public(req, TranscriptDoc.model_validate(req.snapshot))


# ------------------------------------------------------------ the student's unofficial view and corrections

@router.get("/me/unofficial-transcript", response_model=TranscriptDoc)
async def unofficial_transcript(
    session: SessionDep, from_year: int | None = None, to_year: int | None = None,
    user: CurrentUser = Depends(get_current_user),
) -> TranscriptDoc:
    """The student's own record, watermarked "Unofficial", with no ID (when the school allows it)."""
    _candidate(user)
    settings = await run_in_threadpool(ReportCardService.settings_row, session, user.org_id)
    if not settings.transcript_unofficial_view:
        raise HTTPException(status_code=403, detail="Your school doesn't show an unofficial transcript.")
    await release_connection(session)
    people = await people_of([user.id], user.org_id)
    org, org_type = await org_of(user.org_id)
    source = ReportCardService.transcript_source(settings, org_type)
    return await run_in_threadpool(
        TranscriptService.build, session, user.org_id, user.id, source, from_year or 1950, to_year or 2100,
        people.get(user.id, Person(name="")), org, None, None, None, True,
    )


@router.post("/transcripts/{request_id}/reissue", response_model=TranscriptRequestDetail)
async def reissue_transcript(
    request_id: UUID, session: SessionDep, user: CurrentUser = Depends(require_permission(P.TRANSCRIPTS_ISSUE)),
) -> TranscriptRequestDetail:
    """Issue a corrected transcript with a new ID; the old one says "Superseded by ..."."""
    old = await run_in_threadpool(TranscriptService.for_staff, session, request_id, user.org_id)
    if old.status != TR_ISSUED:
        raise HTTPException(status_code=409, detail="Only an issued transcript can be reissued.")
    settings = await run_in_threadpool(ReportCardService.settings_row, session, user.org_id)
    student_id, holder = old.student_id, old.holder_name
    await release_connection(session)
    people = await people_of([student_id], user.org_id)
    org, org_type = await org_of(user.org_id)
    source = ReportCardService.transcript_source(settings, org_type)

    def work() -> TranscriptRequest:
        fresh = TranscriptService.for_staff(session, request_id, user.org_id)
        return TranscriptService.reissue(session, fresh, user.id, people.get(student_id, Person(name=holder)), org, source)

    new = await run_in_threadpool(work)
    out = TranscriptService.detail(new, TranscriptDoc.model_validate(new.snapshot))
    emails = _issued_emails(new, org.name, reissued=True)
    await release_connection(session)
    await notifications.send(emails)
    return out
