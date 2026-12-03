"""
Transcripts: a candidate asks for their record over a range of years; once any
fee is paid (online through Juwazi, or recorded by staff when paid at the
school), staff issue it. Issuing freezes a snapshot with a public verify ID.

Schools' transcripts are built from published term report cards; other
organisations' (course creators, certification bodies...) from every exam result.
"""
from datetime import date, datetime, timedelta, timezone
from math import ceil
from uuid import UUID

from fastapi import HTTPException
from sqlmodel import Session, col, func, or_, select

from cbt_service.database.models.attempt import AttemptModel
from cbt_service.database.models.certificate import STATUS_VALID, Certificate
from cbt_service.database.models.exam import ExamModel
from cbt_service.database.models.period import Period
from cbt_service.database.models.report_card import (
    BATCH_PUBLISHED, SOURCE_REPORT_CARDS, TR_AWAITING_PAYMENT, TR_CANCELLED, TR_ISSUED, TR_PENDING, TR_REJECTED,
    TR_REVOKED, EnteredResult, PastResult, ReportBatch, ReportCard, TranscriptRequest,
)
from cbt_service.database.models.subject import SubjectModel
from cbt_service.schemas.report_card_schemas import (
    CardOrg, CardStudent, CardSubject, DocSignatory, ReportCardDoc, TranscriptSummary, TranscriptDoc, TranscriptExamRow, TranscriptOptions,
    TranscriptPage, TranscriptRequestCreate, TranscriptRequestDetail, TranscriptRequestRead, TranscriptSession,
    TranscriptTermRow,
)
from cbt_service.services.certificate_service import CertificateService
from cbt_service.services.certificates.codes import make_access_code, make_code
from cbt_service.services.marking.scoring import pass_threshold
from cbt_service.services.report_card_service import Person, ReportCardService, signatory_for
from cbt_service.services.report_cards.compute import round_half_up

OPEN_STATUSES: tuple[str, ...] = (TR_AWAITING_PAYMENT, TR_PENDING)
UNPAID_DAYS: int = 7          # unpaid requests are cancelled after this


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _term_rank(name: str) -> int:
    """First / Second / Third term (or semester) in that order; anything else after."""
    n = name.lower()
    for i, word in enumerate(("first", "second", "third", "fourth"), start=1):
        if word in n or n.startswith(str(i)):
            return i
    return 9


def _year(d: datetime | None) -> int | None:
    return d.year if d is not None else None


class TranscriptService:

    # ------------------------------------------------------------ building the document

    @staticmethod
    def _term_rows(
        session: Session, org_id: UUID, student_id: UUID, from_year: int | None, to_year: int | None,
    ) -> list[tuple[tuple[int, int, int, int], str, TranscriptTermRow]]:
        """(sort key, session name, term row) for the student's published report cards."""
        rows = session.exec(
            select(ReportCard, ReportBatch, Period)
            .join(ReportBatch, col(ReportBatch.id) == col(ReportCard.batch_id))
            .join(Period, col(Period.id) == col(ReportBatch.term_id))
            .where(
                ReportCard.student_id == student_id, ReportBatch.org_id == org_id,
                ReportBatch.status == BATCH_PUBLISHED, col(ReportCard.withheld).is_(False),
                col(ReportCard.snapshot).is_not(None),
            )
        ).all()
        parents = {
            p.id: p for p in session.exec(
                select(Period).where(col(Period.id).in_({t.parent_id for _, _, t in rows if t.parent_id}))
            ).all()
        } if rows else {}
        out: list[tuple[tuple[int, int, int, int], str, TranscriptTermRow]] = []
        for card, batch, term in rows:
            year = term.starts_on.year if term.starts_on else _year(batch.published_at)
            if year is not None and ((from_year and year < from_year) or (to_year and year > to_year)):
                continue
            doc = ReportCardDoc.model_validate(card.snapshot)
            parent = parents.get(term.parent_id) if term.parent_id else None
            parent_year = parent.starts_on.year if parent and parent.starts_on else (year or 0)
            key = (parent_year, parent.position if parent else 0, year or 0, term.position)
            out.append((key, doc.session_name or "", TranscriptTermRow(
                term_name=doc.term_name, class_name=doc.class_name, subjects=doc.subjects,
                average=doc.average, position=doc.position, class_size=doc.class_size, code=doc.code,
            )))
        # Terms entered by staff (e.g. from before the school used Juwazi).
        for past in session.exec(
            select(PastResult).where(PastResult.org_id == org_id, PastResult.student_id == student_id)
        ).all():
            if (from_year and past.year < from_year) or (to_year and past.year > to_year):
                continue
            out.append(((past.year, 0, past.year, _term_rank(past.term_name)), past.session_name, TranscriptTermRow(
                term_name=past.term_name, class_name=past.class_name or "",
                subjects=[
                    CardSubject(
                        name=str(x["name"]), marks={}, total=round_half_up(float(x["score"])),
                        grade=str(x.get("grade") or ""), remark=str(x.get("remark") or ""),
                        position=None, class_average=None, highest=None, lowest=None,
                    )
                    for x in past.subjects
                ],
                average=past.average, position=past.position, class_size=past.class_size, code=None, entered=True,
            )))
        out.sort(key=lambda r: r[0])
        return out

    @staticmethod
    def _exam_rows(
        session: Session, org_id: UUID, student_id: UUID, from_year: int | None, to_year: int | None,
    ) -> list[TranscriptExamRow]:
        """The student's best fully marked result on each exam whose results are released."""
        attempts = session.exec(
            select(AttemptModel.exam_id, func.max(func.coalesce(AttemptModel.scored_at, AttemptModel.submitted_at)))
            .where(
                AttemptModel.student_id == student_id, AttemptModel.org_id == org_id,
                col(AttemptModel.practice).is_(False),
            )
            .group_by(col(AttemptModel.exam_id))
        ).all()
        dates: dict[UUID, datetime | None] = {exam_id: when for exam_id, when in attempts}
        exams = {
            e.id: e for e in session.exec(
                select(ExamModel).where(col(ExamModel.id).in_(list(dates)), col(ExamModel.show_result_immediately).is_(True))
            ).all()
        }
        standings = CertificateService.standings(session, list(exams), [student_id])
        subjects = ReportCardService.subject_names(session, org_id, {e.subject_id for e in exams.values()})
        certs = {
            c.exam_id: c.code for c in session.exec(
                select(Certificate).where(
                    Certificate.student_id == student_id, col(Certificate.exam_id).in_(list(exams)),
                    Certificate.status == STATUS_VALID,
                )
            ).all()
        }
        rows: list[TranscriptExamRow] = []
        for exam_id, exam in exams.items():
            standing = standings.get((exam_id, student_id))
            if standing is None or standing.score is None:
                continue
            when = dates.get(exam_id)
            year = _year(when)
            if year is not None and ((from_year and year < from_year) or (to_year and year > to_year)):
                continue
            threshold = pass_threshold(exam.pass_mark)        # percent
            rows.append(TranscriptExamRow(
                date=when, exam_title=exam.title, subject_name=subjects.get(exam.subject_id),
                score=round(standing.score, 1),
                passed=(standing.score >= threshold) if threshold is not None else None,
                certificate_code=certs.get(exam_id),
            ))
        for e in session.exec(
            select(EnteredResult).where(EnteredResult.org_id == org_id, EnteredResult.student_id == student_id)
        ).all():
            if (from_year and e.taken_on.year < from_year) or (to_year and e.taken_on.year > to_year):
                continue
            rows.append(TranscriptExamRow(
                date=datetime(e.taken_on.year, e.taken_on.month, e.taken_on.day, tzinfo=timezone.utc),
                exam_title=e.title, subject_name=e.subject_name, score=round(e.score, 1), passed=e.passed,
                certificate_code=None, entered=True,
            ))
        def when_of(r: TranscriptExamRow) -> datetime:
            d = r.date or datetime.min
            return d if d.tzinfo is not None else d.replace(tzinfo=timezone.utc)

        rows.sort(key=when_of)
        return rows

    @staticmethod
    def build(
        session: Session, org_id: UUID, student_id: UUID, source: str, from_year: int, to_year: int,
        person: Person, org: CardOrg, code: str | None, issued_at: datetime | None,
        signatory: DocSignatory | None = None, unofficial: bool = False,
    ) -> TranscriptDoc:
        sessions: list[TranscriptSession] = []
        exams: list[TranscriptExamRow] = []
        overall: float | None = None
        if source == SOURCE_REPORT_CARDS:
            grouped: dict[str, list[TranscriptTermRow]] = {}
            for _, session_name, row in TranscriptService._term_rows(session, org_id, student_id, from_year, to_year):
                grouped.setdefault(session_name, []).append(row)
            for name, terms in grouped.items():
                avgs = [t.average for t in terms if t.average is not None]
                sessions.append(TranscriptSession(
                    session_name=name or "Session", terms=terms,
                    average=round(sum(avgs) / len(avgs), 2) if avgs else None,
                ))
            all_avgs = [t.average for s in sessions for t in s.terms if t.average is not None]
            overall = round(sum(all_avgs) / len(all_avgs), 2) if all_avgs else None
        else:
            exams = TranscriptService._exam_rows(session, org_id, student_id, from_year, to_year)
            overall = round(sum(e.score for e in exams) / len(exams), 2) if exams else None
        return TranscriptDoc(
            code=code, org=org,
            student=CardStudent(id=student_id, name=person.name, admission_no=person.admission_no),
            source=source, from_year=from_year, to_year=to_year,  # type: ignore[arg-type]
            sessions=sessions, exams=exams, overall_average=overall, issued_at=issued_at,
            signatory=signatory, unofficial=unofficial,
        )

    @staticmethod
    def record_years(session: Session, org_id: UUID, student_id: UUID, source: str) -> tuple[int | None, int | None]:
        if source == SOURCE_REPORT_CARDS:
            years: list[int] = []
            for key, _, _ in TranscriptService._term_rows(session, org_id, student_id, None, None):
                if key[2]:
                    years.append(key[2])
        else:
            years = [r.date.year for r in TranscriptService._exam_rows(session, org_id, student_id, None, None) if r.date]
        return (min(years), max(years)) if years else (None, None)

    # ------------------------------------------------------------ requests

    @staticmethod
    def read(
        req: TranscriptRequest, admission_no: str | None = None, processing_days: int | None = None,
    ) -> TranscriptRequestRead:
        due: date | None = None
        if req.status == TR_PENDING and processing_days:
            start = req.paid_at or req.created_at
            due = (start + timedelta(days=processing_days)).date()
        return TranscriptRequestRead(
            id=req.id, student_id=req.student_id, holder_name=req.holder_name, admission_no=admission_no,
            from_year=req.from_year, to_year=req.to_year, purpose=req.purpose, status=req.status,  # type: ignore[arg-type]
            fee=req.fee, currency=req.currency, paid_at=req.paid_at,  # type: ignore[arg-type]
            paid_offline=req.paid_offline_by is not None, rejected_reason=req.rejected_reason,
            revoked_reason=req.revoked_reason, code=req.code, created_at=req.created_at, decided_at=req.decided_at,
            recipient_type=req.recipient_type, recipient_name=req.recipient_name,  # type: ignore[arg-type]
            recipient_email=req.recipient_email, delivery=req.delivery, copies=req.copies,  # type: ignore[arg-type]
            replaced_by_code=req.replaced_by_code, access_code=req.access_code,
            due_by=due, overdue=due is not None and due < _now().date(),
        )

    @staticmethod
    def total_fee(fee: float, printed_extra: float, copies: int, delivery: str) -> float:
        """Copies x fee, plus the printing extra per printed copy."""
        return round(copies * fee + (copies * printed_extra if delivery == "printed" else 0), 2)

    @staticmethod
    def expire_unpaid(session: Session, org_id: UUID, student_id: UUID | None = None) -> None:
        """Requests left unpaid for a week are cancelled."""
        cutoff = _now() - timedelta(days=UNPAID_DAYS)
        stmt = select(TranscriptRequest).where(
            TranscriptRequest.org_id == org_id, TranscriptRequest.status == TR_AWAITING_PAYMENT,
            col(TranscriptRequest.created_at) < cutoff,
        )
        if student_id is not None:
            stmt = stmt.where(TranscriptRequest.student_id == student_id)
        stale = session.exec(stmt).all()
        for req in stale:
            req.status = TR_CANCELLED
            req.rejected_reason = "Not paid within 7 days."
            session.add(req)
        if stale:
            session.commit()

    @staticmethod
    def options(
        session: Session, org_id: UUID, student_id: UUID, org_name: str, org_type: str | None,
    ) -> TranscriptOptions:
        settings = ReportCardService.settings_row(session, org_id)
        source = ReportCardService.transcript_source(settings, org_type)
        first, last = TranscriptService.record_years(session, org_id, student_id, source)
        return TranscriptOptions(
            enabled=settings.transcripts_enabled, fee=settings.transcript_fee,
            printed_extra=settings.transcript_printed_extra, processing_days=settings.transcript_processing_days,
            unofficial_view=settings.transcript_unofficial_view,
            currency=settings.transcript_currency, note=settings.transcript_note,  # type: ignore[arg-type]
            org_name=org_name, first_year=first, last_year=last,
        )

    @staticmethod
    def create(
        session: Session, org_id: UUID, student_id: UUID, holder_name: str, payload: TranscriptRequestCreate,
    ) -> TranscriptRequest:
        settings = ReportCardService.settings_row(session, org_id)
        if not settings.transcripts_enabled:
            raise HTTPException(status_code=409, detail="This organisation isn't taking transcript requests.")
        if payload.from_year > payload.to_year:
            raise HTTPException(status_code=422, detail="The start year must be before the end year.")
        open_one = session.exec(
            select(TranscriptRequest.id).where(
                TranscriptRequest.student_id == student_id, TranscriptRequest.org_id == org_id,
                col(TranscriptRequest.status).in_(OPEN_STATUSES),
            )
        ).first()
        if open_one is not None:
            raise HTTPException(status_code=409, detail="You already have a transcript request in progress.")
        if payload.recipient_type == "institution" and not (payload.recipient_name and payload.recipient_email):
            raise HTTPException(status_code=422, detail="Give the institution's name and email address.")
        fee = TranscriptService.total_fee(
            settings.transcript_fee, settings.transcript_printed_extra, payload.copies, payload.delivery,
        )
        req = TranscriptRequest(
            org_id=org_id, student_id=student_id, holder_name=holder_name, from_year=payload.from_year,
            to_year=payload.to_year, purpose=payload.purpose,
            recipient_type=payload.recipient_type,
            recipient_name=payload.recipient_name if payload.recipient_type == "institution" else None,
            recipient_email=payload.recipient_email if payload.recipient_type == "institution" else None,
            delivery=payload.delivery, copies=payload.copies,
            status=TR_AWAITING_PAYMENT if fee > 0 else TR_PENDING, fee=fee, currency=settings.transcript_currency,
        )
        session.add(req)
        session.commit()
        session.refresh(req)
        return req

    @staticmethod
    def own(session: Session, request_id: UUID, student_id: UUID) -> TranscriptRequest:
        req = session.get(TranscriptRequest, request_id)
        if req is None or req.student_id != student_id:
            raise HTTPException(status_code=404, detail="Request not found.")
        return req

    @staticmethod
    def for_staff(session: Session, request_id: UUID, org_id: UUID) -> TranscriptRequest:
        req = session.get(TranscriptRequest, request_id)
        if req is None or req.org_id != org_id:
            raise HTTPException(status_code=404, detail="Request not found.")
        return req

    @staticmethod
    def mine(session: Session, student_id: UUID, org_id: UUID) -> list[TranscriptRequest]:
        TranscriptService.expire_unpaid(session, org_id, student_id)
        return list(session.exec(
            select(TranscriptRequest).where(TranscriptRequest.student_id == student_id, TranscriptRequest.org_id == org_id)
            .order_by(col(TranscriptRequest.created_at).desc())
        ).all())

    @staticmethod
    def page(
        session: Session, org_id: UUID, *, status: str, q: str, page: int, page_size: int,
    ) -> TranscriptPage:
        TranscriptService.expire_unpaid(session, org_id)
        processing_days = ReportCardService.settings_row(session, org_id).transcript_processing_days
        stmt = select(TranscriptRequest).where(TranscriptRequest.org_id == org_id)
        if status == "open":
            stmt = stmt.where(col(TranscriptRequest.status).in_(OPEN_STATUSES))
        elif status != "all":
            stmt = stmt.where(TranscriptRequest.status == status)
        if q:
            like = f"%{q.strip()}%"
            stmt = stmt.where(or_(col(TranscriptRequest.holder_name).ilike(like), col(TranscriptRequest.code).ilike(like)))
        total: int = session.exec(select(func.count()).select_from(stmt.subquery())).one()
        rows = session.exec(
            stmt.order_by(col(TranscriptRequest.created_at).desc()).offset((page - 1) * page_size).limit(page_size)
        ).all()
        return TranscriptPage(
            items=[TranscriptService.read(r, processing_days=processing_days) for r in rows], total=total,
            page=page, page_size=page_size,
            total_pages=max(1, ceil(total / page_size)),
        )

    # ------------------------------------------------------------ payment and decisions

    @staticmethod
    def mark_paid(session: Session, req: TranscriptRequest, *, reference: str | None, staff_id: UUID | None) -> None:
        if req.status != TR_AWAITING_PAYMENT:
            raise HTTPException(status_code=409, detail="This request isn't waiting for payment.")
        req.status, req.paid_at = TR_PENDING, _now()
        if reference is not None:
            req.payment_reference = reference
        req.paid_offline_by = staff_id
        session.add(req)
        session.commit()

    @staticmethod
    def issue(
        session: Session, req: TranscriptRequest, staff_id: UUID, person: Person, org: CardOrg, source: str,
    ) -> TranscriptRequest:
        if req.status != TR_PENDING:
            raise HTTPException(
                status_code=409,
                detail="Only a paid (or free) request can be issued." if req.status == TR_AWAITING_PAYMENT
                else "This request has already been decided.",
            )
        code = TranscriptService._unused_code(session)
        now = _now()
        doc = TranscriptService.build(
            session, req.org_id, req.student_id, source, req.from_year, req.to_year, person, org, code, now,
            signatory_for(session, req.org_id),
        )
        if not doc.sessions and not doc.exams:
            raise HTTPException(status_code=409, detail="There are no published results in these years to put on a transcript.")
        req.code, req.snapshot, req.access_code = code, doc.model_dump(mode="json"), make_access_code()
        req.status, req.decided_by, req.decided_at = TR_ISSUED, staff_id, now
        req.holder_name = person.name or req.holder_name
        session.add(req)
        session.commit()
        session.refresh(req)
        return req

    @staticmethod
    def _unused_code(session: Session) -> str:
        for _ in range(8):
            candidate = make_code("T")
            if session.exec(select(TranscriptRequest.id).where(TranscriptRequest.code == candidate)).first() is None:
                return candidate
        raise HTTPException(status_code=500, detail="Couldn't make a transcript ID. Please try again.")

    @staticmethod
    def reissue(
        session: Session, old: TranscriptRequest, staff_id: UUID, person: Person, org: CardOrg, source: str,
    ) -> TranscriptRequest:
        """A corrected transcript (e.g. after a result was fixed) with a new ID; the
        old one is revoked and its verify page points to the new one."""
        if old.status != TR_ISSUED:
            raise HTTPException(status_code=409, detail="Only an issued transcript can be reissued.")
        new = TranscriptRequest(
            org_id=old.org_id, student_id=old.student_id, holder_name=old.holder_name, from_year=old.from_year,
            to_year=old.to_year, purpose=old.purpose, recipient_type=old.recipient_type,
            recipient_name=old.recipient_name, recipient_email=old.recipient_email, delivery=old.delivery,
            copies=old.copies, status=TR_PENDING, fee=0, currency=old.currency, paid_at=old.paid_at,
        )
        session.add(new)
        session.flush()
        issued = TranscriptService.issue(session, new, staff_id, person, org, source)
        old.status, old.revoked_reason, old.replaced_by_code = TR_REVOKED, f"Superseded by {issued.code}", issued.code
        session.add(old)
        session.commit()
        session.refresh(issued)
        return issued

    @staticmethod
    def ensure_access_code(session: Session, req: TranscriptRequest) -> None:
        """Transcripts issued before access codes existed get one when the holder or staff look."""
        if req.code and not req.access_code:
            req.access_code = make_access_code()
            session.add(req)
            session.commit()
            session.refresh(req)

    @staticmethod
    def summary(req: TranscriptRequest) -> TranscriptSummary:
        doc = TranscriptDoc.model_validate(req.snapshot)
        return TranscriptSummary(
            code=req.code or "", holder_name=doc.student.name, org=doc.org, from_year=doc.from_year,
            to_year=doc.to_year, sessions=[s.session_name for s in doc.sessions], exams=len(doc.exams),
            issued_at=doc.issued_at,
        )

    @staticmethod
    def reject(session: Session, req: TranscriptRequest, staff_id: UUID, reason: str) -> None:
        if req.status not in OPEN_STATUSES:
            raise HTTPException(status_code=409, detail="This request has already been decided.")
        req.status, req.rejected_reason, req.decided_by, req.decided_at = TR_REJECTED, reason.strip(), staff_id, _now()
        session.add(req)
        session.commit()

    @staticmethod
    def cancel(session: Session, req: TranscriptRequest) -> None:
        if req.status != TR_AWAITING_PAYMENT:
            raise HTTPException(status_code=409, detail="Only a request that hasn't been paid can be cancelled.")
        req.status = TR_CANCELLED
        session.add(req)
        session.commit()

    @staticmethod
    def revoke(session: Session, req: TranscriptRequest, reason: str) -> None:
        if req.status != TR_ISSUED:
            raise HTTPException(status_code=409, detail="Only an issued transcript can be revoked.")
        req.status, req.revoked_reason = TR_REVOKED, reason.strip()
        session.add(req)
        session.commit()

    @staticmethod
    def detail(req: TranscriptRequest, document: TranscriptDoc | None) -> TranscriptRequestDetail:
        return TranscriptRequestDetail(**TranscriptService.read(req).model_dump(), document=document)

    @staticmethod
    def by_code(session: Session, code: str) -> TranscriptRequest | None:
        return session.exec(select(TranscriptRequest).where(TranscriptRequest.code == code)).first()
