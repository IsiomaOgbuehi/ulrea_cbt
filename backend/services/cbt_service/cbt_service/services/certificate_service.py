"""
Certificates for exams: the rule on each exam, issuing (by staff, or
automatically once a qualifying result is visible), revoking and reissuing,
the organisation's register, a candidate's own certificates, and the public
verify lookup.

Names and the organisation's name and logo live in the auth service, so the
routes fetch them (async) and pass them in; everything here is synchronous
database work.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy import ColumnElement
from sqlmodel import Session, col, func, or_, select, update

from cbt_service.core.permissions import P
from cbt_service.database.models.attempt import AttemptModel, ResponseModel
from cbt_service.database.models.certificate import (
    STATUS_REVOKED, STATUS_VALID, TRIGGER_MANUAL, TRIGGER_OFF, TRIGGER_ON_RELEASE,
    Certificate, CertificateDesign as DesignRow, CertificateSettings, ExamCertificateRule,
)
from cbt_service.database.models.enums.attempt_enum import AttemptStatus
from cbt_service.database.models.exam import ExamAssignment, ExamModel
from cbt_service.database.models.subject import SubjectModel
from cbt_service.schemas.certificate_schemas import (
    AwardRequest, Band, CertificateBrief, CertificateCandidate, CertificateDesign, CertificateRow, CertificateRuleRead,
    CertificateRuleUpdate, CertificateSettingsRead, CertificateSettingsUpdate, MyCertificate,
    DesignField, PublicCertificate, PublicOrg, Signatory, UploadedArt,
)
from cbt_service.schemas.current_user import CurrentUser
from cbt_service.services.certificates.codes import make_code
from cbt_service.services.certificates import short_codes
from cbt_service.services.certificates.numbers import BadPattern, check_pattern, render as render_number, uses_seq
from cbt_service.services.exam_service import ExamService
from cbt_service.services.marking.scoring import pass_threshold

DEFAULT_TITLE: str = "Certificate of Achievement"
REASON_MAX: int = 300           # the reason column's size; a filled-in reason can grow past what was typed


@dataclass(frozen=True)
class OrgProfile:
    name: str
    logo_url: str | None = None


@dataclass(frozen=True)
class Rule:
    trigger: str
    min_score: float | None        # as saved on the exam
    effective_min: float | None    # applied: min_score, else the pass mark
    title: str | None
    template: str | None
    valid_for_months: int | None
    saved: bool
    bands: tuple[tuple[str, float], ...] = ()      # (label, min), highest first
    design_id: UUID | None = None

    def band_for(self, score: float | None) -> str | None:
        if score is None:
            return None
        return next((label for label, low in self.bands if score >= low), None)


def _bands(raw: list[dict[str, Any]] | None) -> tuple[tuple[str, float], ...]:
    pairs = [(str(b["label"]), float(b["min"])) for b in raw or [] if b.get("label") is not None]
    return tuple(sorted(pairs, key=lambda b: b[1], reverse=True))


@dataclass(frozen=True)
class Standing:
    """A candidate's best result on an exam."""
    score: float | None            # percent of the best fully-marked attempt
    awaiting_marking: bool         # a submitted attempt still waits for a person


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def add_months(start: datetime, months: int) -> datetime:
    """Same day `months` later (the last day of the month when it doesn't exist)."""
    month_index: int = start.month - 1 + months
    year: int = start.year + month_index // 12
    month: int = month_index % 12 + 1
    days_in_month: list[int] = [31, 29 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 28,
                                31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return start.replace(year=year, month=month, day=min(start.day, days_in_month[month - 1]))


def is_expired(cert: Certificate, now: datetime | None = None) -> bool:
    expires: datetime | None = _aware(cert.expires_at)
    return expires is not None and (now or _now()) >= expires


def _uploaded(raw: Any) -> UploadedArt | None:
    if not isinstance(raw, dict):
        return None
    return UploadedArt(
        background_url=str(raw.get("background_url") or ""), width=int(raw.get("width") or 0),
        height=int(raw.get("height") or 0), fields=[DesignField.model_validate(f) for f in raw.get("fields") or []],
    )


class CertificateService:

    # ------------------------------------------------------------ settings

    @staticmethod
    def settings_for(session: Session, org_id: UUID) -> CertificateSettings:
        """The organisation's settings, or the defaults (not saved) if it has none."""
        return session.get(CertificateSettings, org_id) or CertificateSettings(org_id=org_id)

    @staticmethod
    def settings_read(row: CertificateSettings) -> CertificateSettingsRead:
        return CertificateSettingsRead(
            template=row.template,  # type: ignore[arg-type]
            accent_colour=row.accent_colour,
            signatories=[Signatory(**s) for s in row.signatories],
            default_trigger=row.default_trigger,  # type: ignore[arg-type]
            default_valid_for_months=row.default_valid_for_months,
            show_score_on_verify=row.show_score_on_verify,
            design_id=row.design_id, email_on_issue=row.email_on_issue,
            number_pattern=row.number_pattern, number_next=(row.number_seq or 0) + 1,
        )

    @staticmethod
    def update_settings(session: Session, org_id: UUID, payload: CertificateSettingsUpdate) -> CertificateSettingsRead:
        row: CertificateSettings = session.get(CertificateSettings, org_id) or CertificateSettings(org_id=org_id)
        row.template = payload.template
        row.accent_colour = payload.accent_colour
        row.signatories = [s.model_dump() for s in payload.signatories]
        row.default_trigger = payload.default_trigger
        row.default_valid_for_months = payload.default_valid_for_months
        row.show_score_on_verify = payload.show_score_on_verify
        if payload.design_id is not None and payload.design_id != row.design_id:
            CertificateService.usable_design(session, org_id, payload.design_id)
        row.design_id = payload.design_id
        row.email_on_issue = payload.email_on_issue
        pattern: str | None = (payload.number_pattern or "").strip() or None
        if pattern is not None:
            try:
                pattern = check_pattern(pattern)
            except BadPattern as e:
                raise HTTPException(status_code=422, detail=str(e))
        row.number_pattern = pattern
        row.updated_at = _now()
        session.add(row)
        session.commit()
        session.refresh(row)
        return CertificateService.settings_read(row)

    # ------------------------------------------------------------ rule

    @staticmethod
    def rule_for(session: Session, exam: ExamModel, settings: CertificateSettings | None = None) -> Rule:
        saved: ExamCertificateRule | None = session.get(ExamCertificateRule, exam.id)
        pass_pct: float | None = pass_threshold(exam.pass_mark)
        if saved is not None:
            bands = _bands(saved.bands)
            effective = (
                bands[-1][1] if bands else (saved.min_score if saved.min_score is not None else pass_pct)
            )
            return Rule(
                trigger=saved.trigger, min_score=saved.min_score, effective_min=effective,
                title=saved.title, template=saved.template, valid_for_months=saved.valid_for_months, saved=True,
                bands=bands, design_id=saved.design_id,
            )
        org: CertificateSettings = settings or CertificateService.settings_for(session, exam.org_id)
        return Rule(
            trigger=org.default_trigger, min_score=None, effective_min=pass_pct, title=None, template=None,
            valid_for_months=org.default_valid_for_months, saved=False,
        )

    @staticmethod
    def rule_read(exam: ExamModel, rule: Rule) -> CertificateRuleRead:
        return CertificateRuleRead(
            trigger=rule.trigger,  # type: ignore[arg-type]
            min_score=rule.min_score, effective_min_score=rule.effective_min,
            pass_mark=pass_threshold(exam.pass_mark), title=rule.title,
            template=rule.template,  # type: ignore[arg-type]
            design_id=rule.design_id,
            valid_for_months=rule.valid_for_months, uses_org_default=not rule.saved,
            results_visible=bool(exam.show_result_immediately),
            bands=[Band(label=label, min=low) for label, low in rule.bands],
        )

    @staticmethod
    def update_rule(
        session: Session, exam: ExamModel, payload: CertificateRuleUpdate, current_user: CurrentUser,
    ) -> Rule:
        labels = [b.label.strip().lower() for b in payload.bands]
        if len(set(labels)) != len(labels) or len({b.min for b in payload.bands}) != len(payload.bands):
            raise HTTPException(status_code=422, detail="Each band needs a different name and a different starting score.")
        if (
            payload.trigger != TRIGGER_OFF and not payload.bands and payload.min_score is None
            and pass_threshold(exam.pass_mark) is None
        ):
            raise HTTPException(
                status_code=422,
                detail="This exam has no pass mark. Set a minimum score for certificates, or give the exam a pass mark.",
            )
        row: ExamCertificateRule = session.get(ExamCertificateRule, exam.id) or ExamCertificateRule(
            exam_id=exam.id, org_id=exam.org_id,
        )
        row.trigger = payload.trigger
        row.min_score = payload.min_score
        row.title = payload.title
        row.template = payload.template
        if payload.design_id is not None and payload.design_id != row.design_id:
            CertificateService.usable_design(session, exam.org_id, payload.design_id)
        row.design_id = payload.design_id
        row.valid_for_months = payload.valid_for_months
        row.bands = [{"label": b.label.strip(), "min": b.min} for b in sorted(payload.bands, key=lambda b: -b.min)]
        row.updated_by = current_user.id
        row.updated_at = _now()
        session.add(row)
        session.commit()
        return CertificateService.rule_for(session, exam)

    # ------------------------------------------------------------ standings

    @staticmethod
    def candidate_ids(session: Session, exam_id: UUID) -> list[UUID]:
        """Everyone assigned to the exam, plus anyone with an attempt (practice excluded)."""
        assigned: set[UUID] = set(session.exec(
            select(ExamAssignment.student_id).where(
                ExamAssignment.exam_id == exam_id, col(ExamAssignment.practice).is_(False),
            )
        ).all())
        attempted: set[UUID] = set(session.exec(
            select(AttemptModel.student_id).where(
                AttemptModel.exam_id == exam_id, col(AttemptModel.practice).is_(False),
            )
        ).all())
        return sorted(assigned | attempted, key=str)

    @staticmethod
    def standings(session: Session, exam_ids: list[UUID], student_ids: list[UUID] | None = None) -> dict[tuple[UUID, UUID], Standing]:
        """(exam_id, student_id) -> best fully-marked score, and whether marking is pending."""
        if not exam_ids:
            return {}
        # Fully marked, as on the Results tab: a percentage and no answer still
        # waiting for marks (the status can stay "submitted" after marking).
        unmarked = select(ResponseModel.attempt_id).where(col(ResponseModel.marks_awarded).is_(None))
        stmt = select(
            AttemptModel.exam_id, AttemptModel.student_id, AttemptModel.percentage,
            col(AttemptModel.id).in_(unmarked).label("unmarked"),
        ).where(
            col(AttemptModel.exam_id).in_(exam_ids), col(AttemptModel.practice).is_(False),
            col(AttemptModel.status).in_([AttemptStatus.SCORED, AttemptStatus.SUBMITTED]),
        )
        if student_ids is not None:
            stmt = stmt.where(col(AttemptModel.student_id).in_(student_ids))
        best: dict[tuple[UUID, UUID], float | None] = {}
        pending: set[tuple[UUID, UUID]] = set()
        for exam_id, student_id, pct, has_unmarked in session.exec(stmt).all():
            key = (exam_id, student_id)
            if pct is not None and not has_unmarked:
                current = best.get(key)
                best[key] = pct if current is None else max(current, pct)
            else:
                pending.add(key)
                best.setdefault(key, None)
        return {k: Standing(score=v, awaiting_marking=k in pending and v is None) for k, v in best.items()}

    @staticmethod
    def _qualifies(rule: Rule, standing: Standing | None) -> bool:
        return (
            standing is not None and standing.score is not None and rule.effective_min is not None
            and standing.score >= rule.effective_min
        )

    @staticmethod
    def valid_certificates(session: Session, exam_ids: list[UUID], student_ids: list[UUID] | None = None) -> dict[tuple[UUID, UUID], Certificate]:
        if not exam_ids:
            return {}
        stmt = select(Certificate).where(col(Certificate.exam_id).in_(exam_ids), Certificate.status == STATUS_VALID)
        if student_ids is not None:
            stmt = stmt.where(col(Certificate.student_id).in_(student_ids))
        out: dict[tuple[UUID, UUID], Certificate] = {}
        for cert in session.exec(stmt).all():
            assert cert.exam_id is not None
            out[(cert.exam_id, cert.student_id)] = cert
        return out

    @staticmethod
    def brief(cert: Certificate) -> CertificateBrief:
        return CertificateBrief(
            id=cert.id, code=cert.code, status=cert.status,  # type: ignore[arg-type]
            issued_at=cert.issued_at, expires_at=cert.expires_at, expired=is_expired(cert),
        )

    @staticmethod
    def candidates(
        session: Session, exam: ExamModel, rule: Rule, names: dict[UUID, str], student_ids: list[UUID],
    ) -> list[CertificateCandidate]:
        stand: dict[tuple[UUID, UUID], Standing] = CertificateService.standings(session, [exam.id])
        certs: dict[tuple[UUID, UUID], Certificate] = CertificateService.valid_certificates(session, [exam.id])
        rows: list[CertificateCandidate] = []
        for sid in student_ids:
            s: Standing | None = stand.get((exam.id, sid))
            cert: Certificate | None = certs.get((exam.id, sid))
            state: str
            if cert is not None:
                state = "issued"
            elif s is None:
                state = "missed"
            elif s.score is None:
                state = "awaiting_marking"
            elif CertificateService._qualifies(rule, s):
                state = "eligible"
            else:
                state = "below"
            rows.append(CertificateCandidate(
                student_id=sid, name=names.get(sid) or "Unknown candidate",
                score=s.score if s else None, state=state,  # type: ignore[arg-type]
                certificate=CertificateService.brief(cert) if cert else None,
                band=(cert.band if cert else None) or (rule.band_for(s.score) if s and state == "eligible" else None),
            ))
        order: dict[str, int] = {"eligible": 0, "issued": 1, "awaiting_marking": 2, "below": 3, "missed": 4}
        rows.sort(key=lambda r: (order[r.state], -(r.score or 0), r.name.lower()))
        return rows

    # ------------------------------------------------------------ issuing

    @staticmethod
    def issuable(
        session: Session, exam: ExamModel, rule: Rule, student_ids: list[UUID] | None,
    ) -> tuple[list[UUID], int]:
        """(who will get one, how many asked for are skipped): only those who qualify and have none."""
        pool: list[UUID] = student_ids if student_ids is not None else CertificateService.candidate_ids(session, exam.id)
        stand = CertificateService.standings(session, [exam.id], pool)
        have = CertificateService.valid_certificates(session, [exam.id], pool)
        chosen: list[UUID] = [
            sid for sid in dict.fromkeys(pool)
            if (exam.id, sid) not in have and CertificateService._qualifies(rule, stand.get((exam.id, sid)))
        ]
        return chosen, len(set(pool)) - len(chosen)

    @staticmethod
    def _snapshot(
        exam: ExamModel, subject_name: str | None, title: str, holder: str, score: float | None,
        rule: Rule, settings: CertificateSettings, org: OrgProfile, issued_at: datetime, expires_at: datetime | None,
        design: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "holder_name": holder,
            "title": title,
            "exam_title": exam.title,
            "subject_name": subject_name,
            "score": round(score, 1) if score is not None else None,
            "min_score": rule.effective_min,
            "band": rule.band_for(score),
            "show_score": settings.show_score_on_verify,
            "org": {"name": org.name, "logo_url": org.logo_url},
            "design": design,
            "issued_at": issued_at.isoformat(),
            "expires_at": expires_at.isoformat() if expires_at else None,
        }

    @staticmethod
    def issue(
        session: Session, exam: ExamModel, rule: Rule, student_ids: list[UUID], names: dict[UUID, str],
        org: OrgProfile, actor_id: UUID | None,
    ) -> list[Certificate]:
        """Issue to these students (already checked by `issuable`). One code per certificate."""
        if not student_ids:
            return []
        settings: CertificateSettings = CertificateService.settings_for(session, exam.org_id)
        subject: SubjectModel | None = session.get(SubjectModel, exam.subject_id)
        stand = CertificateService.standings(session, [exam.id], student_ids)
        title: str = rule.title or DEFAULT_TITLE
        now: datetime = _now()
        expires: datetime | None = add_months(now, rule.valid_for_months) if rule.valid_for_months else None
        design: dict[str, Any] = CertificateService.design_snapshot(session, settings, rule.template, rule.design_id)
        issued: list[Certificate] = []
        for sid in student_ids:
            s: Standing | None = stand.get((exam.id, sid))
            holder: str = names.get(sid) or ""
            score: float | None = s.score if s else None
            code: str = CertificateService._unused_code(session)
            own_title: str = short_codes.fill(title, {
                "student_name": holder, "exam": exam.title, "subject": subject.name if subject else "",
                # Only when the issuer shows scores: a hidden score stays hidden.
                "score": short_codes.score_text(score) if settings.show_score_on_verify else "",
                "band": rule.band_for(score) or "", "date": short_codes.cert_date(now),
                "valid_until": short_codes.cert_date(expires), "org": org.name,
            }) or DEFAULT_TITLE
            cert = Certificate(
                code=code, org_id=exam.org_id, student_id=sid, exam_id=exam.id,
                title=own_title, holder_name=holder, score=score, issued_by=actor_id,
                band=rule.band_for(score),
                issued_at=now, expires_at=expires,
                snapshot=CertificateService._snapshot(
                    exam, subject.name if subject else None, own_title, holder, score,
                    rule, settings, org, now, expires, design,
                ),
            )
            session.add(cert)
            issued.append(cert)
        CertificateService._commit_numbered(session, settings, issued, org.name, exam.title, now)
        return issued

    # ------------------------------------------------------------ the school's own numbers

    @staticmethod
    def _number(session: Session, settings: CertificateSettings, certs: list[Certificate], org_name: str,
                exam_title: str | None, now: datetime) -> None:
        """Give each certificate its number from the pattern ({SEQ} reserved atomically)."""
        pattern: str | None = settings.number_pattern
        if not pattern or not certs:
            CertificateService._fill_number(certs)
            return
        first: int = 1
        if uses_seq(pattern):
            seq_col = col(CertificateSettings.number_seq)
            last: int = int(session.execute(
                update(CertificateSettings)
                .where(col(CertificateSettings.org_id) == settings.org_id)
                .values({seq_col: seq_col + len(certs)})
                .returning(seq_col)
            ).scalar_one())
            first = last - len(certs) + 1
        for i, cert in enumerate(certs):
            cert.number = render_number(pattern, seq=first + i, org_name=org_name, exam_title=exam_title, when=now)
            cert.snapshot = {**cert.snapshot, "number": cert.number}
            session.add(cert)
        CertificateService._fill_number(certs)

    @staticmethod
    def _fill_number(certs: list[Certificate]) -> None:
        """{number} and {verify_id} in a title or reason, once the certificate has
        both (the number is empty without a format)."""
        for cert in certs:
            for key in ("title", "reason"):
                text: str | None = cert.snapshot.get(key)
                if short_codes.has_code(text, "number") or short_codes.has_code(text, "verify_id"):
                    filled = short_codes.fill(text, {"number": cert.number or "", "verify_id": cert.code})
                    if key == "reason" and filled:
                        filled = filled[:REASON_MAX]
                    cert.snapshot = {**cert.snapshot, key: filled}
                    setattr(cert, key, filled or getattr(cert, key))

    @staticmethod
    def _commit_numbered(session: Session, settings: CertificateSettings, certs: list[Certificate], org_name: str,
                         exam_title: str | None, now: datetime) -> None:
        """Number and save; a clash of verify IDs or random numbers (very rare) is retried."""
        # Titles as they were before {number} / {verify_id} were filled, for a retry.
        unfilled: list[tuple[str, str | None, dict[str, Any]]] = [(c.title, c.reason, dict(c.snapshot)) for c in certs]
        for attempt in range(3):
            for cert, (title, reason, snapshot) in zip(certs, unfilled):
                cert.title, cert.reason, cert.snapshot = title, reason, snapshot
            CertificateService._number(session, settings, certs, org_name, exam_title, now)
            try:
                session.commit()
                return
            except IntegrityError:
                session.rollback()
                if attempt == 2:
                    raise HTTPException(status_code=409, detail="Couldn't number the certificates. Please try again.")
                for cert in certs:
                    cert.code = CertificateService._unused_code(session)
                    session.add(cert)

    # ------------------------------------------------------------ designs

    @staticmethod
    def usable_design(session: Session, org_id: UUID, design_id: UUID) -> DesignRow:
        row: DesignRow | None = session.get(DesignRow, design_id)
        if row is None or row.org_id != org_id:
            raise HTTPException(status_code=404, detail="Design not found.")
        if row.archived:
            raise HTTPException(status_code=409, detail="That design is archived. Restore it first.")
        return row

    @staticmethod
    def design_snapshot(
        session: Session, settings: CertificateSettings, template: str | None, design_id: UUID | None,
    ) -> dict[str, Any]:
        """What the certificate looks like: this design, else this template, else the organisation's default."""
        base: dict[str, Any] = {"accent_colour": settings.accent_colour, "signatories": list(settings.signatories)}
        chosen: UUID | None = design_id if design_id else (None if template else settings.design_id)
        if chosen is not None:
            row: DesignRow | None = session.get(DesignRow, chosen)
            if row is not None and row.org_id == settings.org_id:
                return {**base, "template": "upload", "design_id": str(row.id), "upload": {
                    "background_url": row.background_url, "width": row.width, "height": row.height,
                    "fields": list(row.fields),
                }}
        return {**base, "template": template or settings.template}

    @staticmethod
    def _unused_code(session: Session) -> str:
        for _ in range(5):
            code: str = make_code("C")
            if session.exec(select(Certificate.id).where(Certificate.code == code)).first() is None:
                return code
        raise HTTPException(status_code=500, detail="Couldn't make a certificate ID. Please try again.")

    # ------------------------------------------------------------ automatic issuing

    @staticmethod
    def due_for_exam(session: Session, exam: ExamModel) -> list[UUID]:
        """Candidates owed an automatic certificate now (rule on release, results visible)."""
        rule = CertificateService.rule_for(session, exam)
        if rule.trigger != TRIGGER_ON_RELEASE or not exam.show_result_immediately:
            return []
        chosen, _ = CertificateService.issuable(session, exam, rule, None)
        return chosen

    @staticmethod
    def due_for_student(session: Session, student_id: UUID) -> list[ExamModel]:
        """Exams where this candidate is owed an automatic certificate now."""
        exam_ids: list[UUID] = list(set(session.exec(
            select(AttemptModel.exam_id).where(
                AttemptModel.student_id == student_id, col(AttemptModel.practice).is_(False),
                AttemptModel.status == AttemptStatus.SCORED,
            )
        ).all()))
        if not exam_ids:
            return []
        exams: list[ExamModel] = list(session.exec(
            select(ExamModel).where(col(ExamModel.id).in_(exam_ids), col(ExamModel.show_result_immediately).is_(True))
        ).all())
        out: list[ExamModel] = []
        for exam in exams:
            rule = CertificateService.rule_for(session, exam)
            if rule.trigger != TRIGGER_ON_RELEASE:
                continue
            chosen, _ = CertificateService.issuable(session, exam, rule, [student_id])
            if chosen:
                out.append(exam)
        return out

    # ------------------------------------------------------------ revoke / reissue

    @staticmethod
    def get_for_staff(session: Session, cert_id: UUID, current_user: CurrentUser) -> Certificate:
        cert: Certificate | None = session.get(Certificate, cert_id)
        if cert is None or cert.org_id != current_user.org_id:
            raise HTTPException(status_code=404, detail="Certificate not found.")
        return cert

    @staticmethod
    def revoke(session: Session, cert: Certificate, reason: str, actor_id: UUID, replaced_by: UUID | None = None) -> Certificate:
        if cert.status == STATUS_REVOKED:
            raise HTTPException(status_code=409, detail="This certificate is already revoked.")
        cert.status = STATUS_REVOKED
        cert.revoked_at = _now()
        cert.revoked_by = actor_id
        cert.revoked_reason = reason.strip()
        cert.replaced_by = replaced_by
        session.add(cert)
        session.commit()
        session.refresh(cert)
        return cert

    # ------------------------------------------------------------ reading

    @staticmethod
    def register(
        session: Session, org_id: UUID, *, q: str, exam_id: UUID | None, status: str, page: int, page_size: int,
    ) -> tuple[list[CertificateRow], int]:
        conds: list[ColumnElement[bool]] = [col(Certificate.org_id) == org_id]
        if exam_id is not None:
            conds.append(col(Certificate.exam_id) == exam_id)
        now: datetime = _now()
        if status == "valid":
            conds.append(col(Certificate.status) == STATUS_VALID)
            conds.append(or_(col(Certificate.expires_at).is_(None), col(Certificate.expires_at) > now))
        elif status == "expired":
            conds.append(col(Certificate.status) == STATUS_VALID)
            conds.append(col(Certificate.expires_at) <= now)
        elif status == "revoked":
            conds.append(col(Certificate.status) == STATUS_REVOKED)
        text: str = q.strip()
        if text:
            pattern = f"%{text.replace('%', '').replace('_', '')}%"
            conds.append(or_(
                col(Certificate.holder_name).ilike(pattern), col(Certificate.code).ilike(pattern),
                col(Certificate.number).ilike(pattern),
            ))
        total: int = int(session.exec(select(func.count()).select_from(Certificate).where(*conds)).one())
        rows = session.exec(
            select(Certificate, ExamModel.title)
            .outerjoin(ExamModel, col(ExamModel.id) == Certificate.exam_id)
            .where(*conds)
            .order_by(col(Certificate.issued_at).desc(), col(Certificate.id))
            .offset((page - 1) * page_size).limit(page_size)
        ).all()
        return [
            CertificateRow(
                id=c.id, code=c.code, student_id=c.student_id, holder_name=c.holder_name, title=c.title,
                exam_id=c.exam_id, exam_title=exam_title, score=c.score, issued_at=c.issued_at,
                expires_at=c.expires_at, status=c.status,  # type: ignore[arg-type]
                expired=is_expired(c, now), revoked_reason=c.revoked_reason, band=c.band,
                kind="award" if c.exam_id is None and c.reason else "exam", verify_count=c.verify_count,
                number=c.number,
            )
            for c, exam_title in rows
        ], total

    @staticmethod
    def public_view(session: Session, cert: Certificate) -> PublicCertificate:
        snap: dict[str, Any] = cert.snapshot or {}
        show_score: bool = bool(snap.get("show_score", True))
        replaced: Certificate | None = session.get(Certificate, cert.replaced_by) if cert.replaced_by else None
        design: dict[str, Any] = snap.get("design") or {}
        org: dict[str, Any] = snap.get("org") or {}
        status: str = STATUS_REVOKED if cert.status == STATUS_REVOKED else ("expired" if is_expired(cert) else STATUS_VALID)
        return PublicCertificate(
            code=cert.code, status=status,  # type: ignore[arg-type]
            holder_name=str(snap.get("holder_name") or cert.holder_name),
            title=str(snap.get("title") or cert.title),
            exam_title=snap.get("exam_title"), subject_name=snap.get("subject_name"),
            score=snap.get("score") if show_score else None,
            passed_label=None if show_score or cert.exam_id is None else (snap.get("band") or "Pass"),
            band=snap.get("band"), reason=snap.get("reason"), number=snap.get("number") or cert.number,
            kind="award" if snap.get("reason") else "exam",
            issued_at=cert.issued_at, expires_at=cert.expires_at,
            revoked_reason=cert.revoked_reason if cert.status == STATUS_REVOKED else None,
            replaced_by_code=replaced.code if replaced else None,
            org=PublicOrg(name=str(org.get("name") or ""), logo_url=org.get("logo_url")),
            design=CertificateDesign(
                template=design.get("template") or "classic",
                accent_colour=design.get("accent_colour"),
                signatories=[Signatory(**s) for s in design.get("signatories") or []],
                upload=_uploaded(design.get("upload")),
            ),
        )

    @staticmethod
    def mine(session: Session, student_id: UUID) -> list[MyCertificate]:
        certs = session.exec(
            select(Certificate).where(Certificate.student_id == student_id).order_by(col(Certificate.issued_at).desc())
        ).all()
        out: list[MyCertificate] = []
        for c in certs:
            view = CertificateService.public_view(session, c)
            # The holder always sees their own score.
            out.append(MyCertificate(**{**view.model_dump(), "score": c.score}, id=c.id, exam_id=c.exam_id))
        return out

    # ------------------------------------------------------------ awards (not tied to an exam)

    @staticmethod
    def issue_award(
        session: Session, org_id: UUID, payload: AwardRequest, names: dict[UUID, str], org: OrgProfile,
        actor_id: UUID | None,
    ) -> list[Certificate]:
        settings: CertificateSettings = CertificateService.settings_for(session, org_id)
        now: datetime = _now()
        months = payload.valid_for_months
        expires: datetime | None = add_months(now, months) if months else None
        design: dict[str, Any] = CertificateService.design_snapshot(session, settings, payload.template, payload.design_id)
        issued: list[Certificate] = []
        for sid in dict.fromkeys(payload.student_ids):
            holder: str = names.get(sid) or ""
            code: str = CertificateService._unused_code(session)
            values: dict[str, str] = {
                "student_name": holder, "org": org.name, "date": short_codes.cert_date(now),
                "valid_until": short_codes.cert_date(expires),
                "exam": "", "subject": "", "score": "", "band": "",
            }
            title: str = short_codes.fill(payload.title, values) or payload.title
            reason: str | None = (short_codes.fill(payload.reason, values) or "")[:REASON_MAX] or None
            snapshot: dict[str, Any] = {
                # As typed, with its {codes}: a reissue fills them in afresh.
                "typed": {"title": payload.title, "reason": payload.reason},
                "holder_name": holder, "title": title, "reason": reason,
                "exam_title": None, "subject_name": None, "score": None, "band": None, "show_score": False,
                "org": {"name": org.name, "logo_url": org.logo_url},
                "design": design,
                "issued_at": now.isoformat(), "expires_at": expires.isoformat() if expires else None,
            }
            cert = Certificate(
                code=code, org_id=org_id, student_id=sid, exam_id=None,
                title=title, reason=reason, holder_name=holder, score=None, issued_by=actor_id,
                issued_at=now, expires_at=expires, snapshot=snapshot,
            )
            session.add(cert)
            issued.append(cert)
        CertificateService._commit_numbered(session, settings, issued, org.name, None, now)
        for cert in issued:
            session.refresh(cert)
        return issued

    @staticmethod
    def record_check(session: Session, cert: Certificate) -> None:
        """Count a look-up on the public verify page."""
        cert.verify_count = (cert.verify_count or 0) + 1
        cert.last_verified_at = _now()
        session.add(cert)
        session.commit()
        session.refresh(cert)

    @staticmethod
    def by_code(session: Session, code: str) -> Certificate | None:
        return session.exec(select(Certificate).where(Certificate.code == code)).first()

    @staticmethod
    def exam_for_staff(session: Session, exam_id: UUID, current_user: CurrentUser, perm: P) -> ExamModel:
        exam: ExamModel = ExamService._get_exam(session, exam_id, current_user.org_id)
        ExamService._assert_can_view(session, exam, current_user, perm)
        return exam


__all__ = ["CertificateService", "OrgProfile", "Rule", "TRIGGER_MANUAL"]
