"""Badges: the library, awarding and revoking, recent awards, a candidate's own, and public verify."""
from math import ceil
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from cbt_service.api.v1.routes.certificates import _names, _org, _within_limit
from cbt_service.clients.auth_client import AuthClient
from cbt_service.core.permissions import P
from cbt_service.core.redis import redis_client as redis_module
from cbt_service.core.storage.file_storage import FileStorage, get_storage
from cbt_service.database.database import SessionDep, release_connection
from cbt_service.database.models.badge import KIND_AUTO, KIND_MANUAL, Badge, BadgeAward
from cbt_service.dependencies import get_current_user, require_permission
from cbt_service.schemas.badge_schemas import (
    AwardBadgesRequest, AwardResult, BackAwardPreview, BadgeAwardPage, BadgeAwardRow, BadgeImageUpload, BadgeRead,
    BadgeWrite, MyBadges, PublicBadge,
)
from cbt_service.schemas.certificate_schemas import RevokeRequest
from cbt_service.schemas.current_user import CurrentUser
from cbt_service.services import notifications
from cbt_service.services.badge_service import BadgeService
from cbt_service.services.certificate_service import CertificateService, OrgProfile
from cbt_service.services.certificates.artwork import is_org_art, store_artwork
from cbt_service.services.certificates.codes import BadCode, normalise
from cbt_service.services.item.bulk_upload_service import read_upload_within_limit

router = APIRouter(tags=["badges"])

VIEW = Depends(require_permission(P.BADGES_AWARD, P.CERTIFICATES_VIEW))
AWARD = Depends(require_permission(P.BADGES_AWARD))
MANAGE = Depends(require_permission(P.BADGES_MANAGE))
ART_FOLDER: str = "badge-art"

Given = list[tuple[UUID, str, str, str, str]]       # (student, holder, badge name, description, code)


def _given(rows: list[BadgeAward]) -> Given:
    return [
        (a.student_id, a.holder_name, str((a.snapshot.get("badge") or {}).get("name") or ""),
         str((a.snapshot.get("badge") or {}).get("description") or ""), a.code)
        for a in rows
    ]


async def _email(org: OrgProfile, given: Given) -> None:
    await notifications.send([
        notifications.badge_awarded(sid, holder, org.name, name, description, code)
        for sid, holder, name, description, code in given
    ])


async def _award(
    session: SessionDep, org_id: UUID, badge_id: UUID, student_ids: list[UUID], actor: UUID | None, note: str | None,
) -> int:
    """Look up names, award, then email (the session is released while waiting on other services)."""
    if not student_ids:
        return 0
    await release_connection(session)
    names, org = await _names(student_ids, org_id), await _org(org_id)

    def work() -> tuple[Given, bool]:
        badge = BadgeService.get(session, org_id, badge_id)
        made = BadgeService.award(session, badge, student_ids, names, org, actor, note)
        return _given(made), CertificateService.settings_for(session, org_id).email_on_issue

    given, wanted = await run_in_threadpool(work)
    if wanted and given:
        await release_connection(session)
        await _email(org, given)
    return len(given)


async def award_due(session: SessionDep, org_id: UUID, student_ids: list[UUID]) -> int:
    """Automatic badges these candidates have just qualified for."""
    due = await run_in_threadpool(BadgeService.due, session, org_id, student_ids)
    plan: list[tuple[UUID, list[UUID]]] = [(b.id, who) for b, who in due]
    total: int = 0
    for badge_id, who in plan:
        total += await _award(session, org_id, badge_id, who, None, None)
    return total


async def award_due_for_exam(session: SessionDep, exam_id: UUID, org_id: UUID) -> int:
    """After an exam's results are shown: badges its candidates now qualify for."""
    ids: list[UUID] = await run_in_threadpool(CertificateService.candidate_ids, session, exam_id)
    return await award_due(session, org_id, ids)


async def _scope(user: CurrentUser) -> set[UUID] | None:
    """None: all candidates. Otherwise only those in the classes this person is assigned to."""
    if user.reach(P.BADGES_AWARD) != "assigned" or user.can(P.BADGES_MANAGE):
        return None
    client = AuthClient(redis_module.redis_client)
    out: set[UUID] = set()
    for cohort_id in await client.staff_cohort_ids(user.id, user.org_id):
        out.update(await client.get_cohort_student_ids(cohort_id, user.org_id))
    return out


# ------------------------------------------------------------ library

@router.get("/badges", response_model=list[BadgeRead])
def list_badges(session: SessionDep, archived: bool = False, user: CurrentUser = VIEW) -> list[BadgeRead]:
    return BadgeService.library(session, user.org_id, archived)


def _check_image(payload: BadgeWrite, org_id: UUID) -> None:
    if payload.image_url and not is_org_art(payload.image_url, org_id, ART_FOLDER):
        raise HTTPException(status_code=422, detail="Upload the badge image through Juwazi first.")


@router.post("/badges", response_model=BadgeRead, status_code=201)
def create_badge(payload: BadgeWrite, session: SessionDep, user: CurrentUser = MANAGE) -> BadgeRead:
    _check_image(payload, user.org_id)
    badge = BadgeService.save(session, user.org_id, payload, user.id)
    return BadgeService.read(session, badge, 0)


@router.put("/badges/{badge_id}", response_model=BadgeRead)
def update_badge(badge_id: UUID, payload: BadgeWrite, session: SessionDep, user: CurrentUser = MANAGE) -> BadgeRead:
    """Awards already given keep the look and criteria they were given with."""
    _check_image(payload, user.org_id)
    badge = BadgeService.save(session, user.org_id, payload, user.id, badge_id)
    return next(b for b in BadgeService.library(session, user.org_id, True) if b.id == badge.id)


@router.post("/badges/{badge_id}/archive", response_model=BadgeRead)
def archive_badge(badge_id: UUID, session: SessionDep, user: CurrentUser = MANAGE) -> BadgeRead:
    """No new awards; awards already given stay valid."""
    badge = BadgeService.set_status(session, user.org_id, badge_id, live=False)
    return next(b for b in BadgeService.library(session, user.org_id, True) if b.id == badge.id)


@router.post("/badges/{badge_id}/restore", response_model=BadgeRead)
def restore_badge(badge_id: UUID, session: SessionDep, user: CurrentUser = MANAGE) -> BadgeRead:
    badge = BadgeService.set_status(session, user.org_id, badge_id, live=True)
    return next(b for b in BadgeService.library(session, user.org_id, True) if b.id == badge.id)


@router.post("/badges/image", response_model=BadgeImageUpload, status_code=201)
async def upload_badge_image(
    file: UploadFile = File(...), user: CurrentUser = MANAGE, storage: FileStorage = Depends(get_storage),
) -> BadgeImageUpload:
    """The organisation's own badge artwork: a PNG or JPG up to 2 MB."""
    data: bytes = await read_upload_within_limit(file, max_bytes=2 * 1024 * 1024)
    url, _, _ = await run_in_threadpool(store_artwork, data, user.org_id, ART_FOLDER, storage, 64)
    return BadgeImageUpload(url=url)


@router.post("/badges/{badge_id}/back-award", response_model=BackAwardPreview)
async def back_award(
    badge_id: UUID, session: SessionDep, apply: bool = False, user: CurrentUser = MANAGE,
) -> BackAwardPreview:
    """An automatic badge for candidates who already qualify: count first (apply=false), then award."""
    badge: Badge = await run_in_threadpool(BadgeService.get, session, user.org_id, badge_id)
    if badge.kind != KIND_AUTO:
        raise HTTPException(status_code=409, detail="Only automatic badges can be back-awarded.")

    def who() -> list[UUID]:
        pool = BadgeService.org_candidates(session, user.org_id)
        due = BadgeService.due(session, user.org_id, pool, only=badge)
        return due[0][1] if due else []

    qualifying: list[UUID] = await run_in_threadpool(who)
    awarded: int = 0
    if apply and qualifying:
        awarded = await _award(session, user.org_id, badge_id, qualifying, None, None)
    return BackAwardPreview(qualifying=len(qualifying), awarded=awarded)


# ------------------------------------------------------------ awarding

@router.post("/badges/{badge_id}/awards", response_model=AwardResult)
async def award_badge(
    badge_id: UUID, payload: AwardBadgesRequest, session: SessionDep, user: CurrentUser = AWARD,
) -> AwardResult:
    badge: Badge = await run_in_threadpool(BadgeService.get, session, user.org_id, badge_id)
    if badge.kind != KIND_MANUAL:
        raise HTTPException(status_code=409, detail="This badge is awarded automatically by its rule.")
    wanted: list[UUID] = list(dict.fromkeys(payload.student_ids))
    await release_connection(session)
    students: list[UUID] = await AuthClient(redis_module.redis_client).filter_student_ids(wanted, user.org_id, include_pending=True)
    scope = await _scope(user)
    if scope is not None:
        students = [s for s in students if s in scope]
    if not students:
        raise HTTPException(status_code=422, detail="None of these are candidates you can award badges to.")
    awarded = await _award(session, user.org_id, badge_id, students, user.id, payload.note)
    return AwardResult(awarded=awarded, skipped=len(wanted) - awarded)


@router.get("/badge-awards", response_model=BadgeAwardPage)
async def list_awards(
    session: SessionDep,
    badge_id: UUID | None = None,
    q: Annotated[str, Query(max_length=100)] = "",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    user: CurrentUser = VIEW,
) -> BadgeAwardPage:
    scope = await _scope(user) if not user.can(P.CERTIFICATES_VIEW) else None
    rows, total = await run_in_threadpool(
        lambda: BadgeService.awards(
            session, user.org_id, badge_id=badge_id, q=q, student_ids=scope, page=page, page_size=page_size,
        )
    )
    return BadgeAwardPage(items=rows, total=total, page=page, page_size=page_size, total_pages=ceil(total / page_size))


@router.post("/badge-awards/{award_id}/revoke", response_model=BadgeAwardRow)
async def revoke_award(
    award_id: UUID, payload: RevokeRequest, session: SessionDep, user: CurrentUser = AWARD,
) -> BadgeAwardRow:
    scope = await _scope(user)
    if scope is not None:
        row: BadgeAward | None = await run_in_threadpool(session.get, BadgeAward, award_id)
        if row is None or row.student_id not in scope:
            raise HTTPException(status_code=404, detail="Award not found.")
    revoked = await run_in_threadpool(BadgeService.revoke, session, user.org_id, award_id, payload.reason, user.id)
    return BadgeService.row(revoked)


# ------------------------------------------------------------ the candidate's own

@router.get("/me/badges", response_model=MyBadges)
async def my_badges(session: SessionDep, user: CurrentUser = Depends(get_current_user)) -> MyBadges:
    """Badges earned (automatic ones owed are awarded first) and progress towards the rest."""
    if not user.is_candidate:
        raise HTTPException(status_code=403, detail="Only candidates have badges.")
    await award_due(session, user.org_id, [user.id])
    return await run_in_threadpool(BadgeService.mine, session, user.org_id, user.id)


# ------------------------------------------------------------ public verify

@router.get("/public/badges/{code}", response_model=PublicBadge)
async def verify_badge(code: str, request: Request, session: SessionDep, count: bool = True) -> PublicBadge:
    if not await _within_limit(request):
        raise HTTPException(status_code=429, detail="Too many checks. Please wait a minute and try again.")
    try:
        kind, canonical = normalise(code)
    except BadCode as e:
        raise HTTPException(status_code=400, detail=str(e))
    if kind != "B":
        raise HTTPException(status_code=404, detail="No badge has this ID.")
    row = await run_in_threadpool(BadgeService.by_code, session, canonical)
    if row is None:
        raise HTTPException(status_code=404, detail="No badge has this ID.")
    if count:
        await run_in_threadpool(BadgeService.record_check, session, row)
    return BadgeService.public(row)
