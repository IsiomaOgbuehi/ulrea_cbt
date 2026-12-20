"""Certificates: exam rules, issuing, the register, settings, a candidate's own, and public verify."""
import logging
from math import ceil
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from cbt_service.clients.auth_client import AuthClient
from cbt_service.core.permissions import P
from cbt_service.core.redis import redis_client as redis_module
from cbt_service.database.database import SessionDep, release_connection
from cbt_service.database.models.certificate import Certificate
from cbt_service.database.models.exam import ExamModel
from cbt_service.dependencies import get_current_user, require_permission, require_staff
from cbt_service.schemas.certificate_schemas import (
    AwardRequest,
    CertificatePage, CertificateRuleRead, CertificateRuleUpdate, CertificateSettingsRead, CertificateSettingsUpdate,
    ExamCertificateRead, IssueRequest, IssueResult, MyCertificate, PublicCertificate, RevokeRequest,
)
from cbt_service.schemas.current_user import CurrentUser
from cbt_service.services.certificate_service import CertificateService, OrgProfile
from cbt_service.services.certificates.codes import BadCode, normalise
from cbt_service.services import notifications

logger: logging.Logger = logging.getLogger(__name__)
router = APIRouter(tags=["certificates"])

VERIFY_LIMIT_PER_MINUTE: int = 30


async def _names(student_ids: list[UUID], org_id: UUID) -> dict[UUID, str]:
    if not student_ids:
        return {}
    users = await AuthClient(redis_module.redis_client).get_users_bulk(student_ids, org_id)
    out: dict[UUID, str] = {}
    for key, u in users.items():
        out[UUID(key)] = f"{u.firstname} {u.lastname}".strip()
    return out


async def _org(org_id: UUID) -> OrgProfile:
    profile = await AuthClient(redis_module.redis_client).org_profile(org_id)
    return OrgProfile(name=profile.get("name") or "", logo_url=profile.get("logo_url"))


Sent = list[tuple[UUID, str, str, str]]     # (student, holder, title, verify code)


def _sent(certs: list[Certificate]) -> Sent:
    return [(c.student_id, c.holder_name, c.title, c.code) for c in certs]


def _email_wanted(session: SessionDep, org_id: UUID) -> bool:
    return CertificateService.settings_for(session, org_id).email_on_issue


async def email_certificates(org: OrgProfile, sent: Sent, what: str | None, reissued: bool = False) -> None:
    """Each holder gets their certificate's link at their login email."""
    await notifications.send([
        notifications.certificate_issued(
            sid, holder, org.name, title, f"{'a corrected certificate: ' if reissued else ''}{what or title}", code,
        )
        for sid, holder, title, code in sent
    ])


async def _issue(session: SessionDep, exam: ExamModel, student_ids: list[UUID], actor_id: UUID | None) -> int:
    """Look up names and the organisation, then issue (the session is released while waiting)."""
    if not student_ids:
        return 0
    exam_id, org_id, exam_title = exam.id, exam.org_id, exam.title
    await release_connection(session)
    names, org = await _names(student_ids, org_id), await _org(org_id)

    def work() -> tuple[Sent, bool]:
        fresh: ExamModel | None = session.get(ExamModel, exam_id)
        assert fresh is not None
        rule = CertificateService.rule_for(session, fresh)
        chosen, _ = CertificateService.issuable(session, fresh, rule, student_ids)   # re-check: nothing doubled
        certs = CertificateService.issue(session, fresh, rule, chosen, names, org, actor_id)
        return _sent(certs), _email_wanted(session, org_id)

    sent, wanted = await run_in_threadpool(work)
    if wanted:
        await release_connection(session)
        await email_certificates(org, sent, exam_title)
    return len(sent)


async def issue_due_for_exam(session: SessionDep, exam: ExamModel) -> int:
    """Automatic certificates owed on this exam (rule "on release", results visible)."""
    due: list[UUID] = await run_in_threadpool(CertificateService.due_for_exam, session, exam)
    return await _issue(session, exam, due, None)


# ------------------------------------------------------------ settings

@router.get("/certificate-settings", response_model=CertificateSettingsRead)
def get_settings(session: SessionDep, current_user: CurrentUser = Depends(require_staff())) -> CertificateSettingsRead:
    return CertificateService.settings_read(CertificateService.settings_for(session, current_user.org_id))


@router.put("/certificate-settings", response_model=CertificateSettingsRead)
def update_settings(
    payload: CertificateSettingsUpdate, session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.CERTIFICATES_SETTINGS)),
) -> CertificateSettingsRead:
    return CertificateService.update_settings(session, current_user.org_id, payload)


# ------------------------------------------------------------ an exam's certificates

@router.get("/exams/{exam_id}/certificate", response_model=ExamCertificateRead)
async def exam_certificate(
    exam_id: UUID, session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.CERTIFICATES_VIEW, P.RESULTS_VIEW)),
) -> ExamCertificateRead:
    """The exam's certificate rule, and every candidate with their score and certificate."""
    perm: P = P.CERTIFICATES_VIEW if current_user.can(P.CERTIFICATES_VIEW) else P.RESULTS_VIEW
    exam = await run_in_threadpool(CertificateService.exam_for_staff, session, exam_id, current_user, perm)
    await issue_due_for_exam(session, exam)
    ids: list[UUID] = await run_in_threadpool(CertificateService.candidate_ids, session, exam_id)
    await release_connection(session)
    names = await _names(ids, current_user.org_id)

    def build() -> ExamCertificateRead:
        fresh = session.get(ExamModel, exam_id)
        assert fresh is not None
        rule = CertificateService.rule_for(session, fresh)
        return ExamCertificateRead(
            rule=CertificateService.rule_read(fresh, rule),
            candidates=CertificateService.candidates(session, fresh, rule, names, ids),
        )

    return await run_in_threadpool(build)


@router.put("/exams/{exam_id}/certificate/rule", response_model=CertificateRuleRead)
async def update_rule(
    exam_id: UUID, payload: CertificateRuleUpdate, session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.CERTIFICATES_ISSUE, P.EXAMS_EDIT)),
) -> CertificateRuleRead:
    perm: P = P.CERTIFICATES_ISSUE if current_user.can(P.CERTIFICATES_ISSUE) else P.EXAMS_EDIT
    exam = await run_in_threadpool(CertificateService.exam_for_staff, session, exam_id, current_user, perm)
    rule = await run_in_threadpool(CertificateService.update_rule, session, exam, payload, current_user)
    await issue_due_for_exam(session, exam)          # switching to automatic covers those who already qualify
    return CertificateService.rule_read(exam, rule)


@router.post("/exams/{exam_id}/certificates", response_model=IssueResult)
async def issue_certificates(
    exam_id: UUID, payload: IssueRequest, session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.CERTIFICATES_ISSUE)),
) -> IssueResult:
    """Issue to the chosen candidates, or to everyone who qualifies. Those below
    the minimum score, waiting for marking, or already holding one are skipped."""
    exam = await run_in_threadpool(CertificateService.exam_for_staff, session, exam_id, current_user, P.CERTIFICATES_ISSUE)
    rule = await run_in_threadpool(CertificateService.rule_for, session, exam)
    if rule.effective_min is None:
        raise HTTPException(status_code=422, detail="Set a minimum score (or a pass mark) before issuing certificates.")
    chosen, skipped = await run_in_threadpool(CertificateService.issuable, session, exam, rule, payload.student_ids)
    issued: int = await _issue(session, exam, chosen, current_user.id)
    return IssueResult(issued=issued, skipped=skipped + (len(chosen) - issued))


# ------------------------------------------------------------ register

@router.get("/certificates", response_model=CertificatePage)
def list_certificates(
    session: SessionDep,
    q: Annotated[str, Query(max_length=100)] = "",
    exam_id: UUID | None = None,
    status: Literal["all", "valid", "expired", "revoked"] = "all",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    current_user: CurrentUser = Depends(require_permission(P.CERTIFICATES_VIEW)),
) -> CertificatePage:
    rows, total = CertificateService.register(
        session, current_user.org_id, q=q, exam_id=exam_id, status=status, page=page, page_size=page_size,
    )
    return CertificatePage(items=rows, total=total, page=page, page_size=page_size, total_pages=ceil(total / page_size))


@router.post("/certificates/{cert_id}/revoke", response_model=MyCertificate)
def revoke_certificate(
    cert_id: UUID, payload: RevokeRequest, session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.CERTIFICATES_ISSUE)),
) -> MyCertificate:
    cert = CertificateService.get_for_staff(session, cert_id, current_user)
    cert = CertificateService.revoke(session, cert, payload.reason, current_user.id)
    view = CertificateService.public_view(session, cert)
    return MyCertificate(**view.model_dump(), id=cert.id, exam_id=cert.exam_id)


@router.post("/certificates/{cert_id}/reissue", response_model=MyCertificate)
async def reissue_certificate(
    cert_id: UUID, session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.CERTIFICATES_ISSUE)),
) -> MyCertificate:
    """A fresh certificate with today's name, design and rule; the old one is
    revoked as "Superseded by …". For exam certificates only."""
    old: Certificate = await run_in_threadpool(CertificateService.get_for_staff, session, cert_id, current_user)
    if old.status != "valid":
        raise HTTPException(status_code=409, detail="Only a valid certificate can be reissued.")
    exam_id, student_id, org_id, old_id = old.exam_id, old.student_id, old.org_id, old.id
    old_design: dict[str, str] = (old.snapshot or {}).get("design") or {}
    old_template: str | None = old_design.get("template")
    typed: dict[str, str | None] = (old.snapshot or {}).get("typed") or {}
    award = AwardRequest(
        title=typed.get("title") or old.title, reason=typed.get("reason") or old.reason or old.title,
        student_ids=[old.student_id],
        template=old_template if old_template in ("classic", "modern", "minimal") else None,  # type: ignore[arg-type]
        design_id=UUID(old_design["design_id"]) if old_design.get("design_id") else None,
    ) if exam_id is None else None
    await release_connection(session)
    names, org = await _names([student_id], org_id), await _org(org_id)

    def work() -> tuple[MyCertificate, Sent, bool]:
        fresh_old = session.get(Certificate, old_id)
        assert fresh_old is not None
        CertificateService.revoke(session, fresh_old, "Superseded by a reissued certificate", current_user.id)
        if award is not None:
            new = CertificateService.issue_award(session, org_id, award, names, org, current_user.id)[0]
        else:
            exam = session.get(ExamModel, exam_id)
            assert exam is not None
            rule = CertificateService.rule_for(session, exam)
            new = CertificateService.issue(session, exam, rule, [student_id], names, org, current_user.id)[0]
        fresh_old.replaced_by = new.id
        fresh_old.revoked_reason = f"Superseded by {new.code}"
        session.add(fresh_old)
        session.commit()
        session.refresh(new)
        view = CertificateService.public_view(session, new)
        mine = MyCertificate(**{**view.model_dump(), "score": new.score}, id=new.id, exam_id=new.exam_id)
        return mine, _sent([new]), _email_wanted(session, org_id)

    mine, sent, wanted = await run_in_threadpool(work)
    if wanted:
        await release_connection(session)
        await email_certificates(org, sent, mine.exam_title or mine.reason, reissued=True)
    return mine


# ------------------------------------------------------------ the candidate's own

@router.get("/me/certificates", response_model=list[MyCertificate])
async def my_certificates(session: SessionDep, current_user: CurrentUser = Depends(get_current_user)) -> list[MyCertificate]:
    """Every certificate the signed-in candidate holds (automatic ones owed are issued first)."""
    if not current_user.is_candidate:
        raise HTTPException(status_code=403, detail="Only candidates have certificates.")
    due: list[ExamModel] = await run_in_threadpool(CertificateService.due_for_student, session, current_user.id)
    for exam in due:
        await _issue(session, exam, [current_user.id], None)
    return await run_in_threadpool(CertificateService.mine, session, current_user.id)


# ------------------------------------------------------------ public verify (no sign-in)

async def _within_limit(request: Request) -> bool:
    forwarded: str = request.headers.get("x-forwarded-for", "")
    ip: str = forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")
    key: str = f"verify-rl:{ip}"
    redis = redis_module.redis_client
    if redis is None:
        return True
    try:
        count = await redis.incr(key)
        if int(count) == 1:
            await redis.expire(key, 60)
        return int(count) <= VERIFY_LIMIT_PER_MINUTE
    except Exception:
        return True          # Redis down: don't block a one-off check


UNLOCK_TRIES: int = 5
UNLOCK_LOCK_SECONDS: int = 15 * 60


def _ip(request: Request) -> str:
    forwarded: str = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")


async def unlock_allowed(request: Request) -> bool:
    """False after 5 wrong access codes from this connection, for 15 minutes."""
    redis = redis_module.redis_client
    if redis is None:
        return True
    try:
        tries = await redis.get(f"unlock-fail:{_ip(request)}")
        return tries is None or int(tries) < UNLOCK_TRIES
    except Exception:
        return True


async def unlock_failed(request: Request) -> None:
    key = f"unlock-fail:{_ip(request)}"
    redis = redis_module.redis_client
    if redis is None:
        return
    try:
        count = await redis.incr(key)
        if int(count) == 1:
            await redis.expire(key, UNLOCK_LOCK_SECONDS)
    except Exception:
        pass


@router.get("/public/certificates/{code}", response_model=PublicCertificate)
async def verify_certificate(code: str, request: Request, session: SessionDep, count: bool = True) -> PublicCertificate:
    """Anyone with the ID (or the QR code) can check a certificate."""
    if not await _within_limit(request):
        raise HTTPException(status_code=429, detail="Too many checks. Please wait a minute and try again.")
    try:
        kind, canonical = normalise(code)
    except BadCode as e:
        raise HTTPException(status_code=400, detail=str(e))
    if kind != "C":
        raise HTTPException(status_code=404, detail="No certificate has this ID.")
    cert = await run_in_threadpool(CertificateService.by_code, session, canonical)
    if cert is None:
        raise HTTPException(status_code=404, detail="No certificate has this ID.")
    if count:      # the app's own viewers pass count=false, so only outside checks are counted
        await run_in_threadpool(CertificateService.record_check, session, cert)
    return await run_in_threadpool(CertificateService.public_view, session, cert)


@router.post("/certificates/awards", response_model=IssueResult)
async def issue_awards(
    payload: AwardRequest, session: SessionDep,
    current_user: CurrentUser = Depends(require_permission(P.CERTIFICATES_ISSUE)),
) -> IssueResult:
    """Certificates not tied to an exam: a prize, service, attendance... Each student gets their own ID."""
    wanted = list(dict.fromkeys(payload.student_ids))
    students = await AuthClient(redis_module.redis_client).filter_student_ids(wanted, current_user.org_id, include_pending=True)
    if not students:
        raise HTTPException(status_code=422, detail="None of these are students of your organisation.")
    if payload.design_id is not None:
        await run_in_threadpool(CertificateService.usable_design, session, current_user.org_id, payload.design_id)
    await release_connection(session)
    names, org = await _names(students, current_user.org_id), await _org(current_user.org_id)
    chosen = payload.model_copy(update={"student_ids": students})

    def work() -> tuple[Sent, bool]:
        certs = CertificateService.issue_award(session, current_user.org_id, chosen, names, org, current_user.id)
        return _sent(certs), _email_wanted(session, current_user.org_id)

    sent, email = await run_in_threadpool(work)
    if email:
        await release_connection(session)
        await email_certificates(org, sent, payload.reason)
    return IssueResult(issued=len(sent), skipped=len(wanted) - len(sent))
