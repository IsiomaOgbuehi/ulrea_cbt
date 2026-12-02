"""
Badges: the organisation's badge library, awarding (by staff, or automatically
by a rule once results are visible), revoking, the candidate's own badges with
progress, and the public verify view.

Automatic rules read results the candidate can already see: the best
fully-marked attempt of each exam whose results are shown. They are checked
when results are released, when a rule is switched on (staff confirm the count
first), and when the candidate opens their badges.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import ColumnElement
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, func, select

from cbt_service.database.models.attempt import AttemptModel
from cbt_service.database.models.badge import (
    AWARD_ACTIVE, AWARD_REVOKED, BADGE_ARCHIVED, BADGE_LIVE, KIND_AUTO, RULE_FINISH, RULE_PASS_ALL, RULE_SCORE,
    Badge, BadgeAward,
)
from cbt_service.database.models.enums.attempt_enum import AttemptStatus
from cbt_service.database.models.exam import ExamModel
from cbt_service.schemas.badge_schemas import (
    BadgeAwardRow, BadgeLook, BadgeProgress, BadgeRead, BadgeRule, BadgeWrite, MyBadges, PublicBadge,
)
from cbt_service.schemas.certificate_schemas import PublicOrg
from cbt_service.services.certificate_service import CertificateService, OrgProfile
from cbt_service.services.certificates.codes import make_code
from cbt_service.services.marking.scoring import pass_threshold

FINISHED: tuple[AttemptStatus, ...] = (AttemptStatus.SCORED, AttemptStatus.SUBMITTED)


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Record:
    """One candidate's results, as far as badge rules need them."""
    best: dict[UUID, float]          # exam -> best visible, fully-marked score
    finished: set[UUID]              # exams finished (practice included)


def _look(b: Badge) -> BadgeLook:
    return BadgeLook(
        name=b.name, description=b.description, icon=b.icon,  # type: ignore[arg-type]
        shape=b.shape, colour=b.colour, image_url=b.image_url,  # type: ignore[arg-type]
    )


def _look_from(snap: dict[str, Any]) -> BadgeLook:
    return BadgeLook.model_validate(snap.get("badge") or {})


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class BadgeService:

    # ------------------------------------------------------------ library

    @staticmethod
    def rule_of(b: Badge) -> BadgeRule | None:
        return BadgeRule.model_validate(b.rule) if b.kind == KIND_AUTO and b.rule else None

    @staticmethod
    def criteria(session: Session, b: Badge) -> str:
        rule = BadgeService.rule_of(b)
        if rule is None:
            return "Awarded by staff"
        if rule.type == RULE_SCORE:
            exams = "any exam" if rule.count == 1 else _plural(rule.count or 1, "exam")
            score = "100%" if rule.min_score == 100 else f"at least {rule.min_score:g}%"
            return f"Score {score} in {exams}"
        if rule.type == RULE_FINISH:
            return f"Finish {_plural(rule.count or 1, 'exam')}"
        titles: list[str] = list(session.exec(
            select(ExamModel.title).where(col(ExamModel.id).in_(rule.exam_ids), ExamModel.org_id == b.org_id)
        ).all())
        listed: str = ", ".join(titles[:4]) + (f" and {len(titles) - 4} more" if len(titles) > 4 else "")
        return f"Pass all {_plural(len(rule.exam_ids), 'exam')}: {listed}" if titles else "Pass the chosen exams"

    @staticmethod
    def read(session: Session, b: Badge, awarded: int) -> BadgeRead:
        return BadgeRead(
            **_look(b).model_dump(), id=b.id, kind=b.kind,  # type: ignore[arg-type]
            rule=BadgeService.rule_of(b), criteria=BadgeService.criteria(session, b),
            status=b.status, awarded=awarded, created_at=b.created_at,  # type: ignore[arg-type]
        )

    @staticmethod
    def library(session: Session, org_id: UUID, archived: bool) -> list[BadgeRead]:
        stmt = select(Badge).where(Badge.org_id == org_id)
        if not archived:
            stmt = stmt.where(Badge.status == BADGE_LIVE)
        badges = list(session.exec(stmt.order_by(col(Badge.created_at).desc())).all())
        counts: dict[UUID, int] = {
            bid: int(n) for bid, n in session.exec(
                select(BadgeAward.badge_id, func.count())
                .where(BadgeAward.org_id == org_id, BadgeAward.status == AWARD_ACTIVE)
                .group_by(col(BadgeAward.badge_id))
            ).all()
        }
        return [BadgeService.read(session, b, counts.get(b.id, 0)) for b in badges]

    @staticmethod
    def get(session: Session, org_id: UUID, badge_id: UUID) -> Badge:
        b: Badge | None = session.get(Badge, badge_id)
        if b is None or b.org_id != org_id:
            raise HTTPException(status_code=404, detail="Badge not found.")
        return b

    @staticmethod
    def save(session: Session, org_id: UUID, payload: BadgeWrite, actor: UUID, badge_id: UUID | None = None) -> Badge:
        if payload.rule is not None and payload.rule.type == RULE_PASS_ALL:
            found = set(session.exec(
                select(ExamModel.id).where(col(ExamModel.id).in_(payload.rule.exam_ids), ExamModel.org_id == org_id)
            ).all())
            if len(found) != len(set(payload.rule.exam_ids)):
                raise HTTPException(status_code=422, detail="One of the chosen exams wasn't found.")
        b: Badge = BadgeService.get(session, org_id, badge_id) if badge_id else Badge(org_id=org_id, name="", created_by=actor)
        b.name, b.description, b.icon, b.shape = payload.name, payload.description, payload.icon, payload.shape
        b.colour, b.image_url, b.kind = payload.colour, payload.image_url, payload.kind
        b.rule = payload.rule.model_dump(mode="json") if payload.rule else {}
        b.updated_at = _now()
        session.add(b)
        session.commit()
        session.refresh(b)
        return b

    @staticmethod
    def set_status(session: Session, org_id: UUID, badge_id: UUID, live: bool) -> Badge:
        b = BadgeService.get(session, org_id, badge_id)
        b.status, b.updated_at = (BADGE_LIVE if live else BADGE_ARCHIVED), _now()
        session.add(b)
        session.commit()
        session.refresh(b)
        return b

    # ------------------------------------------------------------ automatic rules

    @staticmethod
    def records(session: Session, org_id: UUID, student_ids: list[UUID]) -> dict[UUID, Record]:
        out: dict[UUID, Record] = {sid: Record(best={}, finished=set()) for sid in student_ids}
        if not student_ids:
            return out
        finished = session.exec(
            select(AttemptModel.student_id, AttemptModel.exam_id).where(
                AttemptModel.org_id == org_id, col(AttemptModel.student_id).in_(student_ids),
                col(AttemptModel.status).in_(FINISHED),
            ).distinct()
        ).all()
        exam_ids: set[UUID] = set()
        for sid, eid in finished:
            out[sid].finished.add(eid)
            exam_ids.add(eid)
        visible: list[UUID] = list(session.exec(
            select(ExamModel.id).where(
                col(ExamModel.id).in_(list(exam_ids)), col(ExamModel.show_result_immediately).is_(True),
            )
        ).all()) if exam_ids else []
        for (eid, sid), standing in CertificateService.standings(session, visible, student_ids).items():
            if standing.score is not None:
                out[sid].best[eid] = standing.score
        return out

    @staticmethod
    def progress(session: Session, b: Badge, rec: Record) -> tuple[int, int]:
        """(how far, target) towards an automatic badge."""
        rule = BadgeService.rule_of(b)
        if rule is None:
            return 0, 1
        if rule.type == RULE_SCORE:
            assert rule.min_score is not None and rule.count is not None
            return min(rule.count, sum(1 for s in rec.best.values() if s >= rule.min_score)), rule.count
        if rule.type == RULE_FINISH:
            assert rule.count is not None
            return min(rule.count, len(rec.finished)), rule.count
        marks: dict[UUID, float | None] = {
            eid: pass_threshold(pm) for eid, pm in session.exec(
                select(ExamModel.id, ExamModel.pass_mark).where(col(ExamModel.id).in_(rule.exam_ids))
            ).all()
        }
        passed: int = sum(
            1 for eid in rule.exam_ids
            if eid in rec.best and (marks.get(eid) is None or rec.best[eid] >= (marks.get(eid) or 0))
        )
        return passed, len(rule.exam_ids)

    @staticmethod
    def due(session: Session, org_id: UUID, student_ids: list[UUID], only: Badge | None = None) -> list[tuple[Badge, list[UUID]]]:
        """Automatic badges these candidates now qualify for and don't hold."""
        badges: list[Badge] = [only] if only else list(session.exec(
            select(Badge).where(Badge.org_id == org_id, Badge.status == BADGE_LIVE, Badge.kind == KIND_AUTO)
        ).all())
        if not badges or not student_ids:
            return []
        held: set[tuple[UUID, UUID]] = set(session.exec(
            select(BadgeAward.badge_id, BadgeAward.student_id).where(
                col(BadgeAward.badge_id).in_([b.id for b in badges]), col(BadgeAward.student_id).in_(student_ids),
                BadgeAward.status == AWARD_ACTIVE,
            )
        ).all())
        recs = BadgeService.records(session, org_id, student_ids)
        out: list[tuple[Badge, list[UUID]]] = []
        for b in badges:
            who: list[UUID] = []
            for sid in student_ids:
                if (b.id, sid) in held:
                    continue
                value, target = BadgeService.progress(session, b, recs[sid])
                if value >= target:
                    who.append(sid)
            if who:
                out.append((b, who))
        return out

    @staticmethod
    def org_candidates(session: Session, org_id: UUID) -> list[UUID]:
        """Everyone with a finished attempt in the organisation: who an automatic rule could apply to."""
        return list(session.exec(
            select(AttemptModel.student_id).where(
                AttemptModel.org_id == org_id, col(AttemptModel.status).in_(FINISHED),
            ).distinct()
        ).all())

    # ------------------------------------------------------------ awarding

    @staticmethod
    def award(
        session: Session, b: Badge, student_ids: list[UUID], names: dict[UUID, str], org: OrgProfile,
        actor: UUID | None, note: str | None,
    ) -> list[BadgeAward]:
        """Award to those who don't hold it already."""
        if b.status != BADGE_LIVE:
            raise HTTPException(status_code=409, detail="This badge is archived.")
        held: set[UUID] = set(session.exec(
            select(BadgeAward.student_id).where(
                BadgeAward.badge_id == b.id, col(BadgeAward.student_id).in_(student_ids), BadgeAward.status == AWARD_ACTIVE,
            )
        ).all())
        now: datetime = _now()
        look: dict[str, Any] = _look(b).model_dump()
        criteria: str = BadgeService.criteria(session, b)
        made: list[BadgeAward] = []
        for sid in dict.fromkeys(student_ids):
            if sid in held:
                continue
            holder: str = names.get(sid) or ""
            row = BadgeAward(
                code=make_code("B"), org_id=b.org_id, badge_id=b.id, student_id=sid, holder_name=holder, note=note,
                awarded_by=actor, awarded_at=now,
                snapshot={
                    "holder_name": holder, "badge": look, "criteria": criteria,
                    "org": {"name": org.name, "logo_url": org.logo_url},
                },
            )
            session.add(row)
            made.append(row)
        for attempt in range(3):
            try:
                session.commit()
                break
            except IntegrityError:          # a code clash, or awarded at the same moment elsewhere
                session.rollback()
                if attempt == 2:
                    raise HTTPException(status_code=409, detail="Couldn't award the badge. Please try again.")
                taken: set[UUID] = set(session.exec(
                    select(BadgeAward.student_id).where(BadgeAward.badge_id == b.id, BadgeAward.status == AWARD_ACTIVE)
                ).all())
                made = [r for r in made if r.student_id not in taken]
                for r in made:
                    r.code = make_code("B")
                    session.add(r)
        for r in made:
            session.refresh(r)
        return made

    @staticmethod
    def revoke(session: Session, org_id: UUID, award_id: UUID, reason: str, actor: UUID) -> BadgeAward:
        row: BadgeAward | None = session.get(BadgeAward, award_id)
        if row is None or row.org_id != org_id:
            raise HTTPException(status_code=404, detail="Award not found.")
        if row.status == AWARD_REVOKED:
            raise HTTPException(status_code=409, detail="Already revoked.")
        row.status, row.revoked_at, row.revoked_by, row.revoked_reason = AWARD_REVOKED, _now(), actor, reason.strip()
        session.add(row)
        session.commit()
        session.refresh(row)
        return row

    # ------------------------------------------------------------ reading

    @staticmethod
    def row(a: BadgeAward) -> BadgeAwardRow:
        return BadgeAwardRow(
            id=a.id, code=a.code, badge_id=a.badge_id, badge=_look_from(a.snapshot), student_id=a.student_id,
            holder_name=a.holder_name, note=a.note, automatic=a.awarded_by is None, awarded_at=a.awarded_at,
            status=a.status, revoked_reason=a.revoked_reason, verify_count=a.verify_count,  # type: ignore[arg-type]
        )

    @staticmethod
    def awards(
        session: Session, org_id: UUID, *, badge_id: UUID | None, q: str, student_ids: set[UUID] | None,
        page: int, page_size: int,
    ) -> tuple[list[BadgeAwardRow], int]:
        conds: list[ColumnElement[bool]] = [col(BadgeAward.org_id) == org_id]
        if badge_id is not None:
            conds.append(col(BadgeAward.badge_id) == badge_id)
        if student_ids is not None:
            conds.append(col(BadgeAward.student_id).in_(list(student_ids)))
        text: str = q.strip()
        if text:
            like = f"%{text.replace('%', '').replace('_', '')}%"
            conds.append(col(BadgeAward.holder_name).ilike(like) | col(BadgeAward.code).ilike(like))
        total: int = int(session.exec(select(func.count()).select_from(BadgeAward).where(*conds)).one())
        rows = session.exec(
            select(BadgeAward).where(*conds).order_by(col(BadgeAward.awarded_at).desc(), col(BadgeAward.id))
            .offset((page - 1) * page_size).limit(page_size)
        ).all()
        return [BadgeService.row(a) for a in rows], total

    @staticmethod
    def public(a: BadgeAward) -> PublicBadge:
        snap: dict[str, Any] = a.snapshot or {}
        org: dict[str, Any] = snap.get("org") or {}
        return PublicBadge(
            code=a.code, status=a.status,  # type: ignore[arg-type]
            holder_name=str(snap.get("holder_name") or a.holder_name), badge=_look_from(snap),
            criteria=str(snap.get("criteria") or ""), note=a.note, automatic=a.awarded_by is None,
            awarded_at=a.awarded_at, revoked_reason=a.revoked_reason if a.status == AWARD_REVOKED else None,
            org=PublicOrg(name=str(org.get("name") or ""), logo_url=org.get("logo_url")),
        )

    @staticmethod
    def by_code(session: Session, code: str) -> BadgeAward | None:
        return session.exec(select(BadgeAward).where(BadgeAward.code == code)).first()

    @staticmethod
    def record_check(session: Session, a: BadgeAward) -> None:
        a.verify_count = (a.verify_count or 0) + 1
        a.last_verified_at = _now()
        session.add(a)
        session.commit()
        session.refresh(a)

    @staticmethod
    def mine(session: Session, org_id: UUID, student_id: UUID) -> MyBadges:
        earned_rows = list(session.exec(
            select(BadgeAward).where(BadgeAward.student_id == student_id).order_by(col(BadgeAward.awarded_at).desc())
        ).all())
        held: set[UUID] = {a.badge_id for a in earned_rows if a.status == AWARD_ACTIVE}
        autos = [
            b for b in session.exec(
                select(Badge).where(Badge.org_id == org_id, Badge.status == BADGE_LIVE, Badge.kind == KIND_AUTO)
            ).all() if b.id not in held
        ]
        rec = BadgeService.records(session, org_id, [student_id])[student_id]
        towards: list[BadgeProgress] = []
        for b in autos:
            value, target = BadgeService.progress(session, b, rec)
            towards.append(BadgeProgress(
                badge=_look(b), badge_id=b.id, criteria=BadgeService.criteria(session, b), value=value, target=target,
            ))
        towards.sort(key=lambda p: -(p.value / p.target if p.target else 0))
        return MyBadges(earned=[BadgeService.public(a) for a in earned_rows], working_towards=towards)
