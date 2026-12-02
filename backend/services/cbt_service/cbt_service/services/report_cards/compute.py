"""
Report-card arithmetic, kept free of the database so it's easy to test.

- A column's mark from Juwazi = round(exam % / 100 x weight), averaging the
  percentages first when several exams count towards the same column.
- Subject total = the sum of its column marks (0-100); grade from the scale.
- Subject position: competition ranking of totals among students taking the
  subject (85, 85, 80 -> 1st, 1st, 3rd).
- Average = sum of subject totals / subjects taken (2 dp), so a subject a
  student doesn't take doesn't count against them.
- Class position: competition ranking of averages.
"""
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

DEFAULT_COMPONENTS: list[dict[str, Any]] = [
    {"key": "ca1", "label": "CA 1", "weight": 20},
    {"key": "ca2", "label": "CA 2", "weight": 20},
    {"key": "exam", "label": "Exam", "weight": 60},
]

# WAEC-style scale, highest first.
DEFAULT_GRADES: list[dict[str, Any]] = [
    {"grade": "A1", "min": 75, "remark": "Excellent"},
    {"grade": "B2", "min": 70, "remark": "Very good"},
    {"grade": "B3", "min": 65, "remark": "Good"},
    {"grade": "C4", "min": 60, "remark": "Credit"},
    {"grade": "C5", "min": 55, "remark": "Credit"},
    {"grade": "C6", "min": 50, "remark": "Credit"},
    {"grade": "D7", "min": 45, "remark": "Pass"},
    {"grade": "E8", "min": 40, "remark": "Pass"},
    {"grade": "F9", "min": 0, "remark": "Fail"},
]


def round_half_up(x: float) -> int:
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


def mark_from_percent(pct: float, weight: float) -> int:
    return round_half_up(max(0.0, min(100.0, pct)) / 100.0 * weight)


def grade_for(total: float, grades: list[dict[str, Any]]) -> tuple[str, str]:
    """(grade, remark) for a total; ("", "") if the scale is empty."""
    score = round_half_up(total)
    for band in sorted(grades, key=lambda b: float(b["min"]), reverse=True):
        if score >= float(band["min"]):
            return str(band["grade"]), str(band.get("remark") or "")
    return "", ""


def competition_rank(values: dict[UUID, float]) -> dict[UUID, int]:
    """Highest first; ties share a position and the next is skipped."""
    ordered: list[tuple[UUID, float]] = sorted(values.items(), key=lambda kv: kv[1], reverse=True)
    ranks: dict[UUID, int] = {}
    previous: float | None = None
    position = 0
    for i, (key, value) in enumerate(ordered, start=1):
        if previous is None or value != previous:
            position = i
            previous = value
        ranks[key] = position
    return ranks


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


@dataclass
class SubjectResult:
    subject_id: UUID
    name: str
    marks: dict[str, int | None]          # by column key
    total: int
    complete: bool                        # every column has a mark
    grade: str
    remark: str
    position: int | None = None
    class_average: float | None = None
    highest: int | None = None
    lowest: int | None = None


@dataclass
class StudentResult:
    student_id: UUID
    subjects: dict[UUID, SubjectResult] = field(default_factory=dict)
    total: int = 0
    average: float | None = None
    position: int | None = None
    provisional: bool = False             # a subject taken is missing a column


@dataclass
class ClassResult:
    components: list[dict[str, Any]]
    subjects: list[tuple[UUID, str]]      # subjects anyone in the class takes, in name order
    students: dict[UUID, StudentResult]
    class_size: int                       # students with at least one subject
    class_average: float | None


def compute_class(
    components: list[dict[str, Any]],
    grades: list[dict[str, Any]],
    student_ids: list[UUID],
    subject_names: dict[UUID, str],
    marks: dict[tuple[UUID, UUID, str], int],
) -> ClassResult:
    """`marks[(student_id, subject_id, column_key)]` = the column mark, already in
    column units (0..weight). A student takes a subject when they have any mark in it."""
    keys: list[str] = [str(c["key"]) for c in components]
    taking: dict[UUID, set[UUID]] = {}
    for (student_id, subject_id, key) in marks:
        if key in keys:
            taking.setdefault(subject_id, set()).add(student_id)
    subjects: list[tuple[UUID, str]] = sorted(
        ((sid, subject_names.get(sid, "Subject")) for sid in taking), key=lambda x: x[1].lower(),
    )

    students: dict[UUID, StudentResult] = {sid: StudentResult(student_id=sid) for sid in student_ids}
    for subject_id, name in subjects:
        totals: dict[UUID, float] = {}
        for student_id in student_ids:
            if student_id not in taking[subject_id]:
                continue
            row: dict[str, int | None] = {k: marks.get((student_id, subject_id, k)) for k in keys}
            total = sum(v for v in row.values() if v is not None)
            grade, remark = grade_for(total, grades)
            students[student_id].subjects[subject_id] = SubjectResult(
                subject_id=subject_id, name=name, marks=row, total=total,
                complete=all(v is not None for v in row.values()), grade=grade, remark=remark,
            )
            totals[student_id] = total
        if not totals:
            continue
        ranks = competition_rank(totals)
        avg = round(sum(totals.values()) / len(totals), 1)
        hi, lo = int(max(totals.values())), int(min(totals.values()))
        for student_id in totals:
            r = students[student_id].subjects[subject_id]
            r.position, r.class_average, r.highest, r.lowest = ranks[student_id], avg, hi, lo

    averages: dict[UUID, float] = {}
    for s in students.values():
        if not s.subjects:
            continue
        s.total = sum(r.total for r in s.subjects.values())
        s.average = round(s.total / len(s.subjects), 2)
        s.provisional = any(not r.complete for r in s.subjects.values())
        averages[s.student_id] = s.average
    for student_id, rank in competition_rank(averages).items():
        students[student_id].position = rank
    class_average = round(sum(averages.values()) / len(averages), 2) if averages else None
    return ClassResult(
        components=components, subjects=subjects, students=students,
        class_size=len(averages), class_average=class_average,
    )


def validate_components(components: list[dict[str, Any]]) -> str | None:
    """A reason the columns can't be saved, or None."""
    if not 1 <= len(components) <= 8:
        return "Use between 1 and 8 columns."
    keys = [str(c["key"]) for c in components]
    if len(set(keys)) != len(keys):
        return "Two columns have the same name."
    total = sum(float(c["weight"]) for c in components)
    if abs(total - 100) > 1e-9:
        return f"Column weights must add up to 100 (now {total:g})."
    if any(float(c["weight"]) <= 0 for c in components):
        return "Every column needs a weight above 0."
    return None


def validate_grades(grades: list[dict[str, Any]]) -> str | None:
    if not 2 <= len(grades) <= 15:
        return "Use between 2 and 15 grades."
    mins = [float(g["min"]) for g in grades]
    if len(set(mins)) != len(mins):
        return "Two grades start at the same score."
    if min(mins) != 0:
        return "The lowest grade must start at 0."
    if max(mins) > 100:
        return "A grade can't start above 100."
    names = [str(g["grade"]).strip().lower() for g in grades]
    if len(set(names)) != len(names) or any(not n for n in names):
        return "Every grade needs a different name."
    return None
