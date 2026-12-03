"""
Results staff enter by hand: past term results (schools: terms before Juwazi)
and outside results (other organisations: practicals, projects, older modules).
Both appear on transcripts, marked as entered by the organisation.
"""
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlmodel import Session, col, select

from cbt_service.database.models.report_card import EnteredResult, PastResult
from cbt_service.schemas.report_card_schemas import (
    EnteredResultIn, EnteredResultRead, PastResultIn, PastResultRead, PastSubject, UploadPreview,
)
from cbt_service.services.report_card_service import ReportCardService
from cbt_service.services.report_cards.compute import grade_for
from cbt_service.services.report_cards.spreadsheets import EnteredRow, PastRow

# number (lowercased) -> (student id, name)
Matches = dict[str, tuple[UUID, str]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _key(text: str) -> str:
    return " ".join(text.split()).lower()


class EnteredResultsService:

    # ------------------------------------------------------------ past term results

    @staticmethod
    def _subjects(session: Session, org_id: UUID, subjects: list[PastSubject]) -> tuple[list[dict[str, Any]], float]:
        grades = [g.model_dump() for g in ReportCardService.grades_of(ReportCardService.settings_row(session, org_id))]
        out: list[dict[str, Any]] = []
        for s in subjects:
            grade, remark = grade_for(s.score, grades)
            out.append({
                "name": s.name.strip(), "score": round(s.score, 1),
                "grade": (s.grade or "").strip() or grade, "remark": (s.remark or "").strip() or remark,
            })
        average = round(sum(float(x["score"]) for x in out) / len(out), 2)
        return out, average

    @staticmethod
    def past_read(row: PastResult) -> PastResultRead:
        return PastResultRead(
            id=row.id, student_id=row.student_id, session_name=row.session_name, term_name=row.term_name,
            class_name=row.class_name, year=row.year, position=row.position, class_size=row.class_size,
            subjects=[PastSubject.model_validate(s) for s in row.subjects], average=row.average,
            updated_at=row.updated_at,
        )

    @staticmethod
    def past_for(session: Session, org_id: UUID, student_id: UUID) -> list[PastResult]:
        return list(session.exec(
            select(PastResult).where(PastResult.org_id == org_id, PastResult.student_id == student_id)
            .order_by(col(PastResult.year), col(PastResult.session_name), col(PastResult.term_name))
        ).all())

    @staticmethod
    def _same_term(session: Session, org_id: UUID, student_id: UUID, session_name: str, term_name: str) -> PastResult | None:
        for row in EnteredResultsService.past_for(session, org_id, student_id):
            if _key(row.session_name) == _key(session_name) and _key(row.term_name) == _key(term_name):
                return row
        return None

    @staticmethod
    def save_past(
        session: Session, org_id: UUID, student_id: UUID, payload: PastResultIn, actor: UUID,
        result_id: UUID | None = None,
    ) -> PastResult:
        names = [_key(s.name) for s in payload.subjects]
        if len(set(names)) != len(names):
            raise HTTPException(status_code=422, detail="A subject is listed twice.")
        if payload.position and payload.class_size and payload.position > payload.class_size:
            raise HTTPException(status_code=422, detail="The position can't be more than the class size.")
        if result_id is not None:
            row = session.get(PastResult, result_id)
            if row is None or row.org_id != org_id:
                raise HTTPException(status_code=404, detail="Result not found.")
            clash = EnteredResultsService._same_term(session, org_id, row.student_id, payload.session_name, payload.term_name)
            if clash is not None and clash.id != row.id:
                raise HTTPException(status_code=409, detail="This student already has results for that term.")
        else:
            if EnteredResultsService._same_term(session, org_id, student_id, payload.session_name, payload.term_name):
                raise HTTPException(status_code=409, detail="This student already has results for that term. Edit them instead.")
            row = PastResult(
                org_id=org_id, student_id=student_id, session_name="", term_name="", year=payload.year,
                created_by=actor,
            )
        subjects, average = EnteredResultsService._subjects(session, org_id, payload.subjects)
        row.session_name, row.term_name = payload.session_name.strip(), payload.term_name.strip()
        row.class_name = (payload.class_name or "").strip() or None
        row.year, row.subjects, row.average = payload.year, subjects, average
        row.position, row.class_size, row.updated_at = payload.position, payload.class_size, _now()
        session.add(row)
        session.commit()
        session.refresh(row)
        return row

    @staticmethod
    def delete_past(session: Session, org_id: UUID, result_id: UUID) -> None:
        row = session.get(PastResult, result_id)
        if row is None or row.org_id != org_id:
            raise HTTPException(status_code=404, detail="Result not found.")
        session.delete(row)
        session.commit()

    @staticmethod
    def apply_past_upload(
        session: Session, org_id: UUID, rows: list[PastRow], read: int, problems: list[str], matches: Matches,
        actor: UUID, apply: bool,
    ) -> UploadPreview:
        problems = list(problems)
        terms: dict[tuple[UUID, str, str], list[PastRow]] = defaultdict(list)
        for r in rows:
            found = matches.get(r.number.strip().lower())
            if found is None:
                problems.append(f"Row {r.line}: no student with admission no {r.number}.")
                continue
            terms[(found[0], _key(r.session_name), _key(r.term_name))].append(r)
        records: list[tuple[UUID, PastResultIn]] = []
        for (student_id, _, _), group in terms.items():
            seen: set[str] = set()
            subjects: list[PastSubject] = []
            for r in group:
                if _key(r.subject) in seen:
                    problems.append(f"Row {r.line}: {r.subject} is listed twice for this term.")
                    continue
                seen.add(_key(r.subject))
                subjects.append(PastSubject(name=r.subject, score=r.score, grade=r.grade))
            first = group[0]
            records.append((student_id, PastResultIn(
                session_name=first.session_name, term_name=first.term_name, year=first.year,
                class_name=next((r.class_name for r in group if r.class_name), None), subjects=subjects,
                position=next((r.position for r in group if r.position), None),
                class_size=next((r.class_size for r in group if r.class_size), None),
            )))
        replaced = 0
        for student_id, payload in records:
            existing = EnteredResultsService._same_term(session, org_id, student_id, payload.session_name, payload.term_name)
            if existing is not None:
                replaced += 1
            if apply:
                EnteredResultsService.save_past(
                    session, org_id, student_id, payload, actor, existing.id if existing else None,
                )
        return UploadPreview(
            rows=read, students=len({sid for sid, _ in records}), records=len(records), replaced=replaced,
            problems=problems, applied=apply,
        )

    # ------------------------------------------------------------ outside results

    @staticmethod
    def entered_read(row: EnteredResult) -> EnteredResultRead:
        return EnteredResultRead(
            id=row.id, student_id=row.student_id, title=row.title, subject_name=row.subject_name,
            taken_on=row.taken_on, score=row.score, passed=row.passed, created_at=row.created_at,
        )

    @staticmethod
    def entered_for(session: Session, org_id: UUID, student_id: UUID) -> list[EnteredResult]:
        return list(session.exec(
            select(EnteredResult).where(EnteredResult.org_id == org_id, EnteredResult.student_id == student_id)
            .order_by(col(EnteredResult.taken_on))
        ).all())

    @staticmethod
    def save_entered(
        session: Session, org_id: UUID, student_id: UUID, payload: EnteredResultIn, actor: UUID,
        result_id: UUID | None = None,
    ) -> EnteredResult:
        if result_id is not None:
            row = session.get(EnteredResult, result_id)
            if row is None or row.org_id != org_id:
                raise HTTPException(status_code=404, detail="Result not found.")
        else:
            row = EnteredResult(
                org_id=org_id, student_id=student_id, title="", taken_on=payload.taken_on, score=0, created_by=actor,
            )
        row.title, row.subject_name = payload.title.strip(), (payload.subject_name or "").strip() or None
        row.taken_on, row.score, row.passed = payload.taken_on, round(payload.score, 1), payload.passed
        session.add(row)
        session.commit()
        session.refresh(row)
        return row

    @staticmethod
    def delete_entered(session: Session, org_id: UUID, result_id: UUID) -> None:
        row = session.get(EnteredResult, result_id)
        if row is None or row.org_id != org_id:
            raise HTTPException(status_code=404, detail="Result not found.")
        session.delete(row)
        session.commit()

    @staticmethod
    def apply_entered_upload(
        session: Session, org_id: UUID, rows: list[EnteredRow], read: int, problems: list[str], matches: Matches,
        actor: UUID, apply: bool,
    ) -> UploadPreview:
        problems = list(problems)
        records: list[tuple[UUID, EnteredResultIn]] = []
        for r in rows:
            found = matches.get(r.number.strip().lower())
            if found is None:
                problems.append(f"Row {r.line}: no candidate with number {r.number}.")
                continue
            records.append((found[0], EnteredResultIn(
                title=r.title, subject_name=r.subject, taken_on=r.taken_on, score=r.score, passed=r.passed,
            )))
        replaced = 0
        for student_id, payload in records:
            existing = next((
                e for e in EnteredResultsService.entered_for(session, org_id, student_id)
                if _key(e.title) == _key(payload.title) and e.taken_on == payload.taken_on
            ), None)
            if existing is not None:
                replaced += 1
            if apply:
                EnteredResultsService.save_entered(
                    session, org_id, student_id, payload, actor, existing.id if existing else None,
                )
        return UploadPreview(
            rows=read, students=len({sid for sid, _ in records}), records=len(records), replaced=replaced,
            problems=problems, applied=apply,
        )
