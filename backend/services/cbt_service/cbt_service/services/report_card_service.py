"""
Term report cards: settings, which report-card column an exam counts towards,
score sheets, the class broadsheet, comments, and the approve/publish flow.

Names, class lists and the organisation's name live in the auth service, so the
routes fetch them (async) and pass them in; everything here is synchronous
database work.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlmodel import Session, col, select

from cbt_service.clients.auth_client import CohortMemberRef, CohortRef
from cbt_service.core.permissions import P
from cbt_service.database.models.enums.item_subject_enums import PeriodStatus
from cbt_service.database.models.certificate import CertificateSettings
from cbt_service.database.models.exam import ExamModel
from cbt_service.database.models.period import Period
from cbt_service.database.models.report_card import (
    BATCH_APPROVED, BATCH_DRAFT, BATCH_PENDING, BATCH_PUBLISHED, SOURCE_EXAMS, SOURCE_REPORT_CARDS,
    ExamReportLink, ReportBatch, ReportCard, ReportSettings, ScoreEntry,
)
from cbt_service.database.models.subject import SubjectAssignment, SubjectModel
from cbt_service.schemas.current_user import CurrentUser
from cbt_service.schemas.report_card_schemas import (
    BatchAbilities, BatchRead, Broadsheet, BroadsheetRow, BroadsheetSubject, CardOrg, CardStudent,
    CardSubject, ClassRow, CommentsUpdate, Component, DocSignatory, ExamRef, ExamReportLinkRead, GradeBand, TermRef,
    MyReportCard, ReportCardDoc, ReportSettingsRead, ReportSettingsUpdate, ScoreSheetRead,
    ScoreSheetUpdate, SheetCell, SheetColumn, SheetRow, SubjectSheetRef, TranscriptSettingsUpdate,
)
from cbt_service.services.certificate_service import CertificateService
from cbt_service.services.certificates.codes import make_access_code, make_code
from cbt_service.services.report_cards.compute import (
    DEFAULT_COMPONENTS, DEFAULT_GRADES, ClassResult, compute_class, mark_from_percent, round_half_up,
    validate_components, validate_grades,
)

# Organisation types whose transcripts are built from term report cards.
SCHOOL_TYPES: frozenset[str] = frozenset({"school", "university"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Person:
    name: str
    admission_no: str | None = None


@dataclass(frozen=True)
class Access:
    """What the signed-in staff member may do with report cards."""
    view_all: bool
    enter_all: bool
    comment_all: bool
    my_cohorts: frozenset[UUID]
    my_subjects: frozenset[UUID]
    enter_assigned: bool
    comment_assigned: bool
    approve: bool
    publish: bool

    def sees_class(self, cohort_id: UUID) -> bool:
        return self.view_all or self.approve or self.publish or cohort_id in self.my_cohorts

    def edits_subject(self, subject_id: UUID) -> bool:
        return self.enter_all or (self.enter_assigned and subject_id in self.my_subjects)

    def views_subject(self, cohort_id: UUID, subject_id: UUID) -> bool:
        return self.sees_class(cohort_id) or self.edits_subject(subject_id)

    def comments_on(self, cohort_id: UUID) -> bool:
        return self.comment_all or (self.comment_assigned and cohort_id in self.my_cohorts)

    def any_access(self) -> bool:
        return self.view_all or self.approve or self.publish or bool(self.my_cohorts) or bool(self.my_subjects)


def needs_cohort_lookup(user: CurrentUser) -> bool:
    """Whether "assigned" reach means asking auth which classes the person has."""
    return "assigned" in {user.reach(P.REPORT_CARDS_VIEW), user.reach(P.REPORT_CARDS_COMMENT)}


def access_for(session: Session, user: CurrentUser, my_cohorts: set[UUID]) -> Access:
    if user.is_candidate or not user.can(P.REPORT_CARDS_VIEW):
        raise HTTPException(status_code=403, detail="Insufficient permissions.")
    enter = user.reach(P.REPORT_CARDS_ENTER_SCORES)
    my_subjects: set[UUID] = set()
    if enter == "assigned":
        my_subjects = set(session.exec(
            select(SubjectAssignment.subject_id).where(
                SubjectAssignment.assigned_to == user.id, SubjectAssignment.org_id == user.org_id,
            )
        ).all())
    comment = user.reach(P.REPORT_CARDS_COMMENT)
    return Access(
        view_all=user.reach(P.REPORT_CARDS_VIEW) == "all",
        enter_all=enter == "all", enter_assigned=enter == "assigned",
        comment_all=comment == "all", comment_assigned=comment == "assigned",
        my_cohorts=frozenset(my_cohorts), my_subjects=frozenset(my_subjects),
        approve=user.can(P.REPORT_CARDS_APPROVE), publish=user.can(P.REPORT_CARDS_PUBLISH),
    )


def _forbid() -> HTTPException:
    return HTTPException(status_code=403, detail="Insufficient permissions.")


@dataclass
class Marks:
    """The marks of a class for a term: by (student, subject, column)."""
    values: dict[tuple[UUID, UUID, str], int] = field(default_factory=dict)
    sources: dict[tuple[UUID, UUID, str], str] = field(default_factory=dict)
    percents: dict[tuple[UUID, UUID, str], float] = field(default_factory=dict)
    linked: dict[UUID, dict[str, list[ExamRef]]] = field(default_factory=dict)   # subject -> column -> exams


def signatory_for(session: Session, org_id: UUID) -> DocSignatory | None:
    """Who signs report cards and transcripts: the principal (or head) among the
    certificate signatories, else the first one."""
    settings = session.get(CertificateSettings, org_id)
    people = [s for s in (settings.signatories if settings else []) if s.get("name")]
    if not people:
        return None
    chosen = next(
        (s for s in people if any(w in str(s.get("role") or "").lower() for w in ("principal", "head", "rector", "director"))),
        people[0],
    )
    return DocSignatory(name=str(chosen["name"]), role=str(chosen.get("role") or ""), signature_url=chosen.get("signature_url"))


class ReportCardService:

    # ------------------------------------------------------------ settings

    @staticmethod
    def settings_row(session: Session, org_id: UUID) -> ReportSettings:
        row = session.get(ReportSettings, org_id)
        if row is None:
            row = ReportSettings(org_id=org_id, components=list(DEFAULT_COMPONENTS), grades=list(DEFAULT_GRADES))
        return row

    @staticmethod
    def components_of(row: ReportSettings) -> list[Component]:
        return [Component.model_validate(c) for c in (row.components or DEFAULT_COMPONENTS)]

    @staticmethod
    def grades_of(row: ReportSettings) -> list[GradeBand]:
        bands = [GradeBand.model_validate(g) for g in (row.grades or DEFAULT_GRADES)]
        return sorted(bands, key=lambda b: b.min, reverse=True)

    @staticmethod
    def transcript_source(row: ReportSettings, org_type: str | None) -> str:
        if row.transcript_source in (SOURCE_REPORT_CARDS, SOURCE_EXAMS):
            return row.transcript_source
        return SOURCE_REPORT_CARDS if (org_type or "") in SCHOOL_TYPES else SOURCE_EXAMS

    @staticmethod
    def settings_read(row: ReportSettings, org_type: str | None) -> ReportSettingsRead:
        return ReportSettingsRead(
            components=ReportCardService.components_of(row), grades=ReportCardService.grades_of(row),
            show_position=row.show_position, require_approval=row.require_approval,
            publish_on_approval=row.publish_on_approval, students_can_view=row.students_can_view,
            email_on_publish=row.email_on_publish,
            transcripts_enabled=row.transcripts_enabled,
            transcript_source=ReportCardService.transcript_source(row, org_type),  # type: ignore[arg-type]
            transcript_source_set=row.transcript_source is not None,
            transcript_fee=row.transcript_fee, transcript_currency=row.transcript_currency,  # type: ignore[arg-type]
            transcript_note=row.transcript_note, transcript_printed_extra=row.transcript_printed_extra,
            transcript_processing_days=row.transcript_processing_days,
            transcript_unofficial_view=row.transcript_unofficial_view,
        )

    @staticmethod
    def update_settings(session: Session, org_id: UUID, payload: ReportSettingsUpdate, actor: UUID) -> ReportSettings:
        comps: list[dict[str, Any]] = [c.model_dump() for c in payload.components]
        grades: list[dict[str, Any]] = [g.model_dump() for g in payload.grades]
        problem = validate_components(comps) or validate_grades(grades)
        if problem:
            raise HTTPException(status_code=422, detail=problem)
        row = ReportCardService.settings_row(session, org_id)
        removed = {str(c["key"]) for c in (row.components or [])} - {str(c["key"]) for c in comps}
        if removed and session.exec(
            select(ExamReportLink.exam_id).where(
                ExamReportLink.org_id == org_id, col(ExamReportLink.component_key).in_(removed),
            )
        ).first() is not None:
            raise HTTPException(
                status_code=409,
                detail="An exam still counts towards a column you removed. Change that exam's report card column first.",
            )
        row.components, row.grades = comps, grades
        row.show_position, row.require_approval = payload.show_position, payload.require_approval
        row.publish_on_approval, row.students_can_view = payload.publish_on_approval, payload.students_can_view
        row.email_on_publish = payload.email_on_publish
        row.updated_by, row.updated_at = actor, _now()
        session.add(row)
        session.commit()
        session.refresh(row)
        return row

    @staticmethod
    def update_transcript_settings(
        session: Session, org_id: UUID, payload: TranscriptSettingsUpdate, actor: UUID,
    ) -> ReportSettings:
        row = ReportCardService.settings_row(session, org_id)
        row.transcripts_enabled = payload.transcripts_enabled
        row.transcript_source = payload.transcript_source
        row.transcript_fee = round(payload.transcript_fee, 2)
        row.transcript_currency = payload.transcript_currency
        row.transcript_note = payload.transcript_note
        row.transcript_printed_extra = round(payload.transcript_printed_extra, 2)
        row.transcript_processing_days = payload.transcript_processing_days
        row.transcript_unofficial_view = payload.transcript_unofficial_view
        row.updated_by, row.updated_at = actor, _now()
        session.add(row)
        session.commit()
        session.refresh(row)
        return row

    # ------------------------------------------------------------ an exam's column

    @staticmethod
    def _exam(session: Session, exam_id: UUID, user: CurrentUser) -> ExamModel:
        exam = session.get(ExamModel, exam_id)
        if exam is None or exam.org_id != user.org_id:
            raise HTTPException(status_code=404, detail="Exam not found.")
        return exam

    @staticmethod
    def link_read(session: Session, exam_id: UUID, user: CurrentUser) -> ExamReportLinkRead:
        exam = ReportCardService._exam(session, exam_id, user)
        link = session.get(ExamReportLink, exam_id)
        periods = session.exec(
            select(Period).where(Period.org_id == user.org_id, Period.status != PeriodStatus.ARCHIVED.value)
        ).all()
        parents = {p.id: p for p in periods if p.parent_id is None}

        def order(t: Period) -> tuple[int, int, int, str]:
            parent = parents.get(t.parent_id) if t.parent_id else None
            start = parent.starts_on.toordinal() if parent is not None and parent.starts_on else 0
            return (-start, parent.position if parent is not None else 0, t.position, t.name)

        terms = sorted((p for p in periods if p.parent_id in parents), key=order)
        term = next((t for t in terms if t.id == exam.period_id), None)
        if term is None and exam.period_id:
            found = session.get(Period, exam.period_id)
            term = found if found is not None and found.parent_id is not None else None

        def label(t: Period) -> str:
            parent = parents.get(t.parent_id) if t.parent_id else None
            return f"{t.name} · {parent.name}" if parent else t.name

        return ExamReportLinkRead(
            component_key=link.component_key if link else None,
            components=ReportCardService.components_of(ReportCardService.settings_row(session, user.org_id)),
            term_id=term.id if term else None, term_name=label(term) if term else None,
            terms=[TermRef(id=t.id, name=label(t)) for t in terms],
        )

    @staticmethod
    def link_update(
        session: Session, exam_id: UUID, key: str | None, user: CurrentUser, term_id: UUID | None = None,
    ) -> ExamReportLinkRead:
        exam = ReportCardService._exam(session, exam_id, user)
        if not (user.can(P.EXAMS_EDIT) or user.can(P.REPORT_CARDS_ENTER_SCORES)):
            raise _forbid()
        if term_id is not None and term_id != exam.period_id:
            ReportCardService.term(session, term_id, user.org_id)       # must be a term of this organisation
            exam.period_id = term_id
            session.add(exam)
        link = session.get(ExamReportLink, exam_id)
        if key is None:
            if link is not None:
                session.delete(link)
        else:
            keys = {c.key for c in ReportCardService.components_of(ReportCardService.settings_row(session, user.org_id))}
            if key not in keys:
                raise HTTPException(status_code=422, detail="That report card column doesn't exist.")
            if link is None:
                link = ExamReportLink(exam_id=exam.id, org_id=exam.org_id, component_key=key)
            link.component_key, link.updated_by, link.updated_at = key, user.id, _now()
            session.add(link)
        session.commit()
        return ReportCardService.link_read(session, exam_id, user)

    # ------------------------------------------------------------ terms and classes

    @staticmethod
    def term(session: Session, term_id: UUID, org_id: UUID) -> Period:
        term = session.get(Period, term_id)
        if term is None or term.org_id != org_id or term.parent_id is None:
            raise HTTPException(status_code=404, detail="Term not found.")
        return term

    @staticmethod
    def term_names(session: Session, term: Period) -> tuple[str, str | None]:
        parent = session.get(Period, term.parent_id) if term.parent_id else None
        return term.name, parent.name if parent else None

    @staticmethod
    def class_rows(
        session: Session, org_id: UUID, term_id: UUID, cohorts: list[CohortRef], access: Access,
    ) -> list[ClassRow]:
        ReportCardService.term(session, term_id, org_id)
        batches = {
            b.cohort_id: b for b in session.exec(
                select(ReportBatch).where(ReportBatch.org_id == org_id, ReportBatch.term_id == term_id)
            ).all()
        }
        rows: list[ClassRow] = []
        for c in cohorts:
            if c.status == "archived" and c.id not in batches:
                continue
            if not (access.sees_class(c.id) or access.enter_all or access.enter_assigned):
                continue
            b = batches.get(c.id)
            rows.append(ClassRow(
                cohort_id=c.id, cohort_name=c.name, academic_year=c.academic_year, cohort_status=c.status,
                batch_id=b.id if b else None, status=b.status if b else "not_started",  # type: ignore[arg-type]
                published_at=b.published_at if b else None,
            ))
        return rows

    @staticmethod
    def ensure_batch(session: Session, org_id: UUID, term_id: UUID, cohort: CohortRef) -> ReportBatch:
        ReportCardService.term(session, term_id, org_id)
        batch = session.exec(
            select(ReportBatch).where(ReportBatch.term_id == term_id, ReportBatch.cohort_id == cohort.id)
        ).first()
        if batch is None:
            batch = ReportBatch(org_id=org_id, term_id=term_id, cohort_id=cohort.id, cohort_name=cohort.name)
            session.add(batch)
            session.commit()
            session.refresh(batch)
        return batch

    @staticmethod
    def batch(session: Session, batch_id: UUID, org_id: UUID) -> ReportBatch:
        batch = session.get(ReportBatch, batch_id)
        if batch is None or batch.org_id != org_id:
            raise HTTPException(status_code=404, detail="Class report cards not found.")
        return batch

    @staticmethod
    def class_student_ids(session: Session, batch: ReportBatch, members: list[CohortMemberRef]) -> list[UUID]:
        """Students in the class for that term: current members, those who left or
        graduated after the term began, and anyone who already has a card."""
        term = session.get(Period, batch.term_id)
        starts: date | None = term.starts_on if term else None
        ids: list[UUID] = []
        for m in members:
            if m.status == "active":
                ids.append(m.student_id)
            elif m.ended_at is not None and (
                (starts is not None and m.ended_at.date() >= starts) or (starts is None and m.status == "graduated")
            ):
                ids.append(m.student_id)
        existing = session.exec(select(ReportCard.student_id).where(ReportCard.batch_id == batch.id)).all()
        return list(dict.fromkeys([*ids, *existing]))

    # ------------------------------------------------------------ marks

    @staticmethod
    def marks(session: Session, batch: ReportBatch, student_ids: list[UUID], settings: ReportSettings) -> Marks:
        out = Marks()
        weights: dict[str, float] = {c.key: c.weight for c in ReportCardService.components_of(settings)}
        links = session.exec(
            select(ExamModel.id, ExamModel.title, ExamModel.subject_id, ExamReportLink.component_key)
            .join(ExamReportLink, col(ExamReportLink.exam_id) == col(ExamModel.id))
            .where(ExamModel.org_id == batch.org_id, ExamModel.period_id == batch.term_id)
        ).all()
        by_target: dict[tuple[UUID, str], list[UUID]] = {}
        for exam_id, title, subject_id, key in links:
            if key not in weights:
                continue
            out.linked.setdefault(subject_id, {}).setdefault(key, []).append(ExamRef(id=exam_id, title=title))
            by_target.setdefault((subject_id, key), []).append(exam_id)
        if by_target and student_ids:
            standings = CertificateService.standings(
                session, [e for ids in by_target.values() for e in ids], student_ids,
            )
            for (subject_id, key), exam_ids in by_target.items():
                for student_id in student_ids:
                    pcts = [
                        s.score for e in exam_ids
                        if (s := standings.get((e, student_id))) is not None and s.score is not None
                    ]
                    if pcts:
                        pct = sum(pcts) / len(pcts)
                        k = (student_id, subject_id, key)
                        out.values[k] = mark_from_percent(pct, weights[key])
                        out.sources[k] = "juwazi"
                        out.percents[k] = round(pct, 1)
        entries = session.exec(
            select(ScoreEntry).where(ScoreEntry.term_id == batch.term_id, ScoreEntry.cohort_id == batch.cohort_id)
        ).all()
        allowed = set(student_ids)
        for e in entries:
            k = (e.student_id, e.subject_id, e.component_key)
            if e.component_key in weights and e.student_id in allowed and k not in out.values:
                out.values[k] = round_half_up(min(e.value, weights[e.component_key]))
                out.sources[k] = "manual"
        return out

    @staticmethod
    def subject_names(session: Session, org_id: UUID, ids: set[UUID] | None = None) -> dict[UUID, str]:
        stmt = select(SubjectModel.id, SubjectModel.name).where(SubjectModel.org_id == org_id)
        if ids is not None:
            stmt = stmt.where(col(SubjectModel.id).in_(ids))
        return {sid: name for sid, name in session.exec(stmt).all()}

    @staticmethod
    def compute(
        session: Session, batch: ReportBatch, student_ids: list[UUID], settings: ReportSettings,
    ) -> tuple[ClassResult, Marks]:
        marks = ReportCardService.marks(session, batch, student_ids, settings)
        names = ReportCardService.subject_names(session, batch.org_id, {k[1] for k in marks.values})
        result = compute_class(
            [c.model_dump() for c in ReportCardService.components_of(settings)],
            [g.model_dump() for g in ReportCardService.grades_of(settings)],
            student_ids, names, marks.values,
        )
        return result, marks

    # ------------------------------------------------------------ the class page

    @staticmethod
    def abilities(batch: ReportBatch, access: Access) -> BatchAbilities:
        return BatchAbilities(
            see_class=access.sees_class(batch.cohort_id), comment=access.comments_on(batch.cohort_id),
            approve=access.approve, publish=access.publish,
        )

    @staticmethod
    def batch_read(
        session: Session, batch: ReportBatch, access: Access, student_ids: list[UUID],
    ) -> BatchRead:
        settings = ReportCardService.settings_row(session, batch.org_id)
        term = ReportCardService.term(session, batch.term_id, batch.org_id)
        term_name, session_name = ReportCardService.term_names(session, term)
        marks = ReportCardService.marks(session, batch, student_ids, settings)
        with_marks = {k[1] for k in marks.values}
        subjects: list[SubjectSheetRef] = []
        for sid, name in sorted(ReportCardService.subject_names(session, batch.org_id).items(), key=lambda x: x[1].lower()):
            can_view = access.views_subject(batch.cohort_id, sid)
            if not can_view and sid not in with_marks:
                continue
            subjects.append(SubjectSheetRef(
                subject_id=sid, name=name, can_view=can_view,
                can_edit=access.edits_subject(sid) and batch.status == BATCH_DRAFT,
                has_marks=sid in with_marks, linked=marks.linked.get(sid, {}),
            ))
        return BatchRead(
            id=batch.id, term_id=batch.term_id, term_name=term_name, session_name=session_name,
            cohort_id=batch.cohort_id, cohort_name=batch.cohort_name, status=batch.status,  # type: ignore[arg-type]
            returned_note=batch.returned_note, submitted_at=batch.submitted_at, approved_at=batch.approved_at,
            published_at=batch.published_at, can=ReportCardService.abilities(batch, access),
            components=ReportCardService.components_of(settings), subjects=subjects,
            require_approval=settings.require_approval, publish_on_approval=settings.publish_on_approval,
            show_position=settings.show_position,
        )

    @staticmethod
    def score_sheet(
        session: Session, batch: ReportBatch, subject_id: UUID, access: Access,
        student_ids: list[UUID], people: dict[UUID, Person],
    ) -> ScoreSheetRead:
        if not access.views_subject(batch.cohort_id, subject_id):
            raise _forbid()
        subject = session.get(SubjectModel, subject_id)
        if subject is None or subject.org_id != batch.org_id:
            raise HTTPException(status_code=404, detail="Subject not found.")
        settings = ReportCardService.settings_row(session, batch.org_id)
        components = ReportCardService.components_of(settings)
        marks = ReportCardService.marks(session, batch, student_ids, settings)
        linked = marks.linked.get(subject_id, {})
        rows: list[SheetRow] = []
        for student_id in student_ids:
            cells: dict[str, SheetCell] = {}
            for c in components:
                k = (student_id, subject_id, c.key)
                cells[c.key] = SheetCell(
                    value=marks.values.get(k), source=marks.sources.get(k),  # type: ignore[arg-type]
                    exam_percent=marks.percents.get(k),
                )
            present = [cell.value for cell in cells.values() if cell.value is not None]
            person = people.get(student_id, Person(name="Unknown"))
            rows.append(SheetRow(
                student_id=student_id, name=person.name, admission_no=person.admission_no,
                cells=cells, total=sum(present) if present else None,
            ))
        rows.sort(key=lambda r: r.name.lower())
        return ScoreSheetRead(
            subject_id=subject_id, subject_name=subject.name,
            editable=access.edits_subject(subject_id) and batch.status == BATCH_DRAFT,
            columns=[SheetColumn(**c.model_dump(), linked_exams=linked.get(c.key, [])) for c in components],
            rows=rows,
        )

    @staticmethod
    def save_sheet(
        session: Session, batch: ReportBatch, subject_id: UUID, payload: ScoreSheetUpdate,
        access: Access, student_ids: list[UUID], actor: UUID,
    ) -> None:
        if not access.edits_subject(subject_id):
            raise _forbid()
        if batch.status != BATCH_DRAFT:
            raise HTTPException(status_code=409, detail="Scores are locked once a class is sent for approval.")
        settings = ReportCardService.settings_row(session, batch.org_id)
        weights = {c.key: c.weight for c in ReportCardService.components_of(settings)}
        marks = ReportCardService.marks(session, batch, student_ids, settings)
        allowed = set(student_ids)
        existing = {
            (e.student_id, e.component_key): e for e in session.exec(
                select(ScoreEntry).where(
                    ScoreEntry.term_id == batch.term_id, ScoreEntry.cohort_id == batch.cohort_id,
                    ScoreEntry.subject_id == subject_id,
                )
            ).all()
        }
        for entry in payload.entries:
            if entry.component_key not in weights:
                raise HTTPException(status_code=422, detail=f"Unknown column {entry.component_key!r}.")
            if entry.student_id not in allowed:
                raise HTTPException(status_code=422, detail="A student isn't in this class.")
            if marks.sources.get((entry.student_id, subject_id, entry.component_key)) == "juwazi":
                continue        # the Juwazi result stands
            if entry.value is not None and entry.value > weights[entry.component_key]:
                raise HTTPException(
                    status_code=422,
                    detail=f"A mark is above the column's maximum ({weights[entry.component_key]:g}).",
                )
            row = existing.get((entry.student_id, entry.component_key))
            if entry.value is None:
                if row is not None:
                    session.delete(row)
                continue
            if row is None:
                row = ScoreEntry(
                    org_id=batch.org_id, term_id=batch.term_id, cohort_id=batch.cohort_id, subject_id=subject_id,
                    student_id=entry.student_id, component_key=entry.component_key, value=entry.value,
                )
            row.value, row.updated_by, row.updated_at = entry.value, actor, _now()
            session.add(row)
        session.commit()
        if batch in session:
            session.refresh(batch)    # stays readable after the connection is released

    @staticmethod
    def cards(session: Session, batch: ReportBatch) -> dict[UUID, ReportCard]:
        return {c.student_id: c for c in session.exec(select(ReportCard).where(ReportCard.batch_id == batch.id)).all()}

    @staticmethod
    def broadsheet(
        session: Session, batch: ReportBatch, access: Access, student_ids: list[UUID], people: dict[UUID, Person],
    ) -> Broadsheet:
        if not access.sees_class(batch.cohort_id) and not access.comments_on(batch.cohort_id):
            raise _forbid()
        settings = ReportCardService.settings_row(session, batch.org_id)
        result, _ = ReportCardService.compute(session, batch, student_ids, settings)
        cards = ReportCardService.cards(session, batch)
        subjects: list[BroadsheetSubject] = []
        for sid, name in result.subjects:
            any_row = next((s.subjects[sid] for s in result.students.values() if sid in s.subjects), None)
            subjects.append(BroadsheetSubject(
                subject_id=sid, name=name,
                class_average=any_row.class_average if any_row else None,
                highest=any_row.highest if any_row else None, lowest=any_row.lowest if any_row else None,
            ))
        rows: list[BroadsheetRow] = []
        for student_id in student_ids:
            s = result.students[student_id]
            card = cards.get(student_id)
            person = people.get(student_id, Person(name="Unknown"))
            rows.append(BroadsheetRow(
                student_id=student_id, name=person.name, admission_no=person.admission_no,
                totals={str(sid): (s.subjects[sid].total if sid in s.subjects else None) for sid, _ in result.subjects},
                total=s.total, average=s.average, position=s.position, provisional=s.provisional,
                withheld=bool(card and card.withheld),
                teacher_comment=card.teacher_comment if card else None,
                principal_comment=card.principal_comment if card else None,
            ))
        rows.sort(key=lambda r: (r.position is None, r.position or 0, r.name.lower()))
        with_results = [r for r in rows if r.average is not None]
        return Broadsheet(
            subjects=subjects, rows=rows, class_size=result.class_size, class_average=result.class_average,
            missing_teacher_comments=sum(1 for r in with_results if not r.teacher_comment),
            missing_principal_comments=sum(1 for r in with_results if not r.principal_comment),
        )

    # ------------------------------------------------------------ comments

    @staticmethod
    def save_comments(
        session: Session, batch: ReportBatch, payload: CommentsUpdate, access: Access, student_ids: list[UUID],
    ) -> None:
        if batch.status == BATCH_PUBLISHED:
            raise HTTPException(status_code=409, detail="Unpublish the class to change comments.")
        allowed = set(student_ids)
        cards = ReportCardService.cards(session, batch)
        for entry in payload.comments:
            if entry.student_id not in allowed:
                raise HTTPException(status_code=422, detail="A student isn't in this class.")
            sent = entry.model_fields_set
            card = cards.get(entry.student_id) or ReportCard(
                org_id=batch.org_id, batch_id=batch.id, student_id=entry.student_id,
            )
            if "teacher_comment" in sent:
                if not access.comments_on(batch.cohort_id):
                    raise _forbid()
                if batch.status != BATCH_DRAFT:
                    raise HTTPException(status_code=409, detail="Class teacher comments are locked once the class is sent for approval.")
                card.teacher_comment = (entry.teacher_comment or "").strip() or None
            if "principal_comment" in sent:
                if not access.approve:
                    raise _forbid()
                card.principal_comment = (entry.principal_comment or "").strip() or None
            card.updated_at = _now()
            session.add(card)
            cards[entry.student_id] = card
        session.commit()
        if batch in session:
            session.refresh(batch)    # stays readable after the connection is released

    # ------------------------------------------------------------ the flow

    @staticmethod
    def _results_need(
        session: Session, batch: ReportBatch, student_ids: list[UUID], principal: bool,
    ) -> None:
        """Every student with results needs the comments for this step."""
        settings = ReportCardService.settings_row(session, batch.org_id)
        result, _ = ReportCardService.compute(session, batch, student_ids, settings)
        if result.class_size == 0:
            raise HTTPException(status_code=409, detail="No student in this class has any marks for this term yet.")
        cards = ReportCardService.cards(session, batch)
        with_results = [sid for sid, s in result.students.items() if s.average is not None]
        missing = sum(1 for sid in with_results if not (cards.get(sid) and cards[sid].teacher_comment))
        if missing:
            raise HTTPException(status_code=409, detail=f"{missing} student(s) still need a class teacher comment.")
        if principal:
            missing = sum(1 for sid in with_results if not (cards.get(sid) and cards[sid].principal_comment))
            if missing:
                raise HTTPException(status_code=409, detail=f"{missing} student(s) still need the principal's comment.")

    @staticmethod
    def submit(
        session: Session, batch: ReportBatch, access: Access, student_ids: list[UUID], actor: UUID,
    ) -> bool:
        """Send for approval. Returns True when this also approved the class
        (approval not required), so the caller publishes if set to."""
        if not access.comments_on(batch.cohort_id):
            raise _forbid()
        if batch.status != BATCH_DRAFT:
            raise HTTPException(status_code=409, detail="This class has already been sent.")
        ReportCardService._results_need(session, batch, student_ids, principal=False)
        settings = ReportCardService.settings_row(session, batch.org_id)
        batch.submitted_by, batch.submitted_at, batch.returned_note = actor, _now(), None
        approved = not settings.require_approval
        if approved:
            batch.status, batch.approved_by, batch.approved_at = BATCH_APPROVED, actor, _now()
        else:
            batch.status = BATCH_PENDING
        session.add(batch)
        session.commit()
        if batch in session:
            session.refresh(batch)    # stays readable after the connection is released
        return approved

    @staticmethod
    def approve(session: Session, batch: ReportBatch, access: Access, student_ids: list[UUID], actor: UUID) -> None:
        if not access.approve:
            raise _forbid()
        if batch.status != BATCH_PENDING:
            raise HTTPException(status_code=409, detail="Only a class waiting for approval can be approved.")
        ReportCardService._results_need(session, batch, student_ids, principal=True)
        batch.status, batch.approved_by, batch.approved_at = BATCH_APPROVED, actor, _now()
        session.add(batch)
        session.commit()
        if batch in session:
            session.refresh(batch)    # stays readable after the connection is released

    @staticmethod
    def return_to_teacher(session: Session, batch: ReportBatch, access: Access, note: str) -> None:
        if not (access.approve or access.publish):
            raise _forbid()
        if batch.status not in (BATCH_PENDING, BATCH_APPROVED):
            raise HTTPException(status_code=409, detail="Only a class sent for approval can be returned.")
        batch.status, batch.returned_note = BATCH_DRAFT, note.strip()
        batch.approved_by = batch.approved_at = None
        session.add(batch)
        session.commit()
        if batch in session:
            session.refresh(batch)    # stays readable after the connection is released

    @staticmethod
    def card_doc(
        batch: ReportBatch, result: ClassResult, student_id: UUID, card: ReportCard | None,
        settings: ReportSettings, person: Person, org: CardOrg, term_name: str, session_name: str | None,
        code: str | None, published_at: datetime | None, signatory: DocSignatory | None = None,
    ) -> ReportCardDoc:
        s = result.students[student_id]
        show = settings.show_position
        subjects = [
            CardSubject(
                name=r.name, marks=r.marks, total=r.total, grade=r.grade, remark=r.remark,
                position=r.position if show else None, class_average=r.class_average,
                highest=r.highest, lowest=r.lowest,
            )
            for sid, _ in result.subjects if (r := s.subjects.get(sid)) is not None
        ]
        return ReportCardDoc(
            code=code, org=org,
            student=CardStudent(id=student_id, name=person.name, admission_no=person.admission_no),
            class_name=batch.cohort_name, term_name=term_name, session_name=session_name,
            components=ReportCardService.components_of(settings), grades=ReportCardService.grades_of(settings),
            subjects=subjects, total=s.total, average=s.average, position=s.position if show else None,
            class_size=result.class_size, class_average=result.class_average,
            teacher_comment=card.teacher_comment if card else None,
            principal_comment=card.principal_comment if card else None,
            provisional=s.provisional, published_at=published_at, signatory=signatory,
        )

    @staticmethod
    def preview(
        session: Session, batch: ReportBatch, student_id: UUID, access: Access, student_ids: list[UUID],
        person: Person, org: CardOrg,
    ) -> ReportCardDoc:
        if not access.sees_class(batch.cohort_id) and not access.comments_on(batch.cohort_id):
            raise _forbid()
        if student_id not in student_ids:
            raise HTTPException(status_code=404, detail="That student isn't in this class.")
        card = ReportCardService.cards(session, batch).get(student_id)
        if batch.status == BATCH_PUBLISHED and card is not None and card.snapshot:
            doc = ReportCardDoc.model_validate(card.snapshot)
            doc.access_code = card.access_code
            return doc
        settings = ReportCardService.settings_row(session, batch.org_id)
        result, _ = ReportCardService.compute(session, batch, student_ids, settings)
        term_name, session_name = ReportCardService.term_names(session, ReportCardService.term(session, batch.term_id, batch.org_id))
        return ReportCardService.card_doc(
            batch, result, student_id, card, settings, person, org, term_name, session_name,
            card.code if card else None, None,
        )

    @staticmethod
    def _unused_code(session: Session, taken: set[str]) -> str:
        for _ in range(8):
            code = make_code("R")
            if code not in taken and session.exec(select(ReportCard.id).where(ReportCard.code == code)).first() is None:
                taken.add(code)
                return code
        raise HTTPException(status_code=500, detail="Couldn't make a report card ID. Please try again.")

    @staticmethod
    def publish(
        session: Session, batch: ReportBatch, student_ids: list[UUID], people: dict[UUID, Person],
        org: CardOrg, actor: UUID, *, check_access: Access | None,
        newly: list[tuple[UUID, str, str, str | None, str]] | None = None,
    ) -> int:
        """Freeze every card and show them to students. Returns how many cards.
        `newly` collects cards published for the first time: (student, name, code, access code, term)."""
        if check_access is not None and not check_access.publish:
            raise _forbid()
        if batch.status != BATCH_APPROVED:
            raise HTTPException(status_code=409, detail="Only an approved class can be published.")
        settings = ReportCardService.settings_row(session, batch.org_id)
        result, _ = ReportCardService.compute(session, batch, student_ids, settings)
        term_name, session_name = ReportCardService.term_names(session, ReportCardService.term(session, batch.term_id, batch.org_id))
        cards = ReportCardService.cards(session, batch)
        signatory = signatory_for(session, batch.org_id)
        now = _now()
        taken: set[str] = set()
        count = 0
        for student_id in student_ids:
            if result.students[student_id].average is None:
                continue          # no results this term: no card
            card = cards.get(student_id) or ReportCard(org_id=batch.org_id, batch_id=batch.id, student_id=student_id)
            first_time: bool = not card.snapshot
            if card.code is None:
                card.code = ReportCardService._unused_code(session, taken)
            if card.access_code is None:
                card.access_code = make_access_code()
            doc = ReportCardService.card_doc(
                batch, result, student_id, card, settings, people.get(student_id, Person(name="Unknown")), org,
                term_name, session_name, card.code, now, signatory,
            )
            card.snapshot, card.updated_at = doc.model_dump(mode="json"), now
            session.add(card)
            count += 1
            if newly is not None and first_time and not card.withheld:
                term_label: str = f"{term_name} {session_name}".strip() if session_name else term_name
                newly.append((student_id, doc.student.name, card.code, card.access_code, term_label))
        batch.status, batch.published_by, batch.published_at = BATCH_PUBLISHED, actor, now
        session.add(batch)
        session.commit()
        if batch in session:
            session.refresh(batch)    # stays readable after the connection is released
        return count

    @staticmethod
    def unpublish(session: Session, batch: ReportBatch, access: Access) -> None:
        if not access.publish:
            raise _forbid()
        if batch.status != BATCH_PUBLISHED:
            raise HTTPException(status_code=409, detail="This class isn't published.")
        batch.status = BATCH_APPROVED
        session.add(batch)
        session.commit()
        if batch in session:
            session.refresh(batch)    # stays readable after the connection is released

    @staticmethod
    def withhold(
        session: Session, batch: ReportBatch, student_id: UUID, reason: str | None, access: Access,
        student_ids: list[UUID],
    ) -> None:
        if not access.publish:
            raise _forbid()
        if student_id not in student_ids:
            raise HTTPException(status_code=404, detail="That student isn't in this class.")
        card = ReportCardService.cards(session, batch).get(student_id) or ReportCard(
            org_id=batch.org_id, batch_id=batch.id, student_id=student_id,
        )
        card.withheld, card.withheld_reason, card.updated_at = reason is not None, reason, _now()
        session.add(card)
        session.commit()
        if batch in session:
            session.refresh(batch)    # stays readable after the connection is released

    # ------------------------------------------------------------ the student's own

    @staticmethod
    def mine(session: Session, student_id: UUID, org_id: UUID) -> list[MyReportCard]:
        settings = ReportCardService.settings_row(session, org_id)
        if not settings.students_can_view:
            return []
        rows = session.exec(
            select(ReportCard, ReportBatch)
            .join(ReportBatch, col(ReportBatch.id) == col(ReportCard.batch_id))
            .where(
                ReportCard.student_id == student_id, ReportBatch.org_id == org_id,
                ReportBatch.status == BATCH_PUBLISHED, col(ReportCard.snapshot).is_not(None),
            )
            .order_by(col(ReportBatch.published_at).desc())
        ).all()
        out: list[MyReportCard] = []
        changed = False
        for card, _ in rows:
            if card.access_code is None:       # cards published before access codes existed
                card.access_code = make_access_code()
                session.add(card)
                changed = True
        if changed:
            session.commit()
        for card, batch in rows:
            doc = ReportCardDoc.model_validate(card.snapshot)
            doc.access_code = card.access_code
            out.append(MyReportCard(
                batch_id=batch.id, term_name=doc.term_name, session_name=doc.session_name,
                class_name=doc.class_name, published_at=batch.published_at, withheld=card.withheld,
                card=None if card.withheld else doc,
            ))
        return out

    @staticmethod
    def by_code(session: Session, code: str) -> tuple[ReportCard, ReportBatch] | None:
        row = session.exec(
            select(ReportCard, ReportBatch)
            .join(ReportBatch, col(ReportBatch.id) == col(ReportCard.batch_id))
            .where(ReportCard.code == code)
        ).first()
        return (row[0], row[1]) if row else None
