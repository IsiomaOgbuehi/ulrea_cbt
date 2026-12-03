"""
Spreadsheets for report cards and transcripts: templates to download, and
reading them back. Nothing here touches the database; rows are matched to
students by the caller.

Rows are read leniently (header names in any case, extra columns ignored,
blank rows skipped) and every row that can't be used is reported with its row
number and the reason, so staff can fix the sheet and upload it again.
"""
import io
from dataclasses import dataclass, field
from datetime import date, datetime

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from cbt_service.schemas.report_card_schemas import ScoreSheetRead, SheetEntry

XLSX_MEDIA_TYPE: str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_ROWS: int = 5000
Cell = str | int | float | bool | date | datetime | None


class SheetError(ValueError):
    """The file isn't a spreadsheet we can read, or its header row is wrong."""


def _book(title: str, headers: list[str], example: list[list[Cell]], notes: list[str]) -> bytes:
    wb = openpyxl.Workbook()
    ws: Worksheet = wb.active  # type: ignore[assignment]
    ws.title = title[:31]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F2937")
    for row in example:
        ws.append(row)
    for i, h in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(12, min(40, len(h) + 4))
    ws.freeze_panes = "A2"
    if notes:
        info: Worksheet = wb.create_sheet("How to fill this in")
        for line in notes:
            info.append([line])
        info.column_dimensions["A"].width = 110
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _cell(v: object) -> Cell:
    """A spreadsheet value as one of the plain types (formulas and the like become text)."""
    if v is None or isinstance(v, (str, int, float, bool, date, datetime)):
        return v
    return str(v)


def _norm(text: Cell) -> str:
    return " ".join(str(text or "").replace(" ", " ").split()).lower()


@dataclass
class Rows:
    """A sheet's data rows, keyed by our column names. `line` is the spreadsheet row number."""
    rows: list[tuple[int, dict[str, Cell]]] = field(default_factory=list)


def _read(data: bytes, columns: dict[str, tuple[str, ...]], required: set[str]) -> Rows:
    """`columns`: our name -> header spellings accepted (already normalised)."""
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception as e:      # openpyxl raises many kinds for a bad file
        raise SheetError("That file isn't an Excel spreadsheet (.xlsx). Download the template and use that.") from e
    ws = wb.worksheets[0]
    it = ws.iter_rows(values_only=True)
    header_row = next(it, None)
    if header_row is None:
        raise SheetError("The spreadsheet is empty.")
    positions: dict[str, int] = {}
    for i, raw in enumerate(header_row):
        h = _norm(_cell(raw))
        for name, spellings in columns.items():
            if name not in positions and (h in spellings or any(h.startswith(sp + " (") for sp in spellings)):
                positions[name] = i
    missing = [columns[name][0] for name in required if name not in positions]
    if missing:
        raise SheetError(f"The first row needs these columns: {', '.join(m.title() for m in missing)}.")
    out = Rows()
    for line, values in enumerate(it, start=2):
        if values is None or all(v is None or str(v).strip() == "" for v in values):
            continue
        if len(out.rows) >= MAX_ROWS:
            raise SheetError(f"Upload at most {MAX_ROWS} rows at a time.")
        out.rows.append((line, {name: (_cell(values[i]) if i < len(values) else None) for name, i in positions.items()}))
    wb.close()
    return out


def _text(v: Cell) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _number(v: Cell) -> float | None:
    """A number, None if blank; raises ValueError if it isn't one."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        raise ValueError
    if isinstance(v, (int, float)):
        return float(v)
    return float(str(v).strip().replace(",", ""))


def _date(v: Cell) -> date | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    text = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError


def _bool(v: Cell) -> bool | None:
    t = _norm(v)
    if not t:
        return None
    if t in ("pass", "passed", "yes", "y", "true", "1"):
        return True
    if t in ("fail", "failed", "no", "n", "false", "0"):
        return False
    raise ValueError


# ------------------------------------------------------------------ score sheets

def score_sheet_template(sheet: ScoreSheetRead) -> bytes:
    headers = ["Admission no", "Name", *[f"{c.label} (max {c.weight:g})" for c in sheet.columns]]
    rows: list[list[Cell]] = []
    for r in sheet.rows:
        row: list[Cell] = [r.admission_no or "", r.name]
        for c in sheet.columns:
            cell = r.cells[c.key]
            row.append(cell.value)
        rows.append(row)
    juwazi = [c.label for c in sheet.columns if c.linked_exams]
    notes = [
        f"{sheet.subject_name}: type each student's marks. Leave a mark empty if it isn't in yet.",
        "Keep the Admission no column as it is: it's how each row is matched to a student.",
        "A mark can't be above its column's maximum.",
    ]
    if juwazi:
        notes.append(f"Marks from Juwazi exams ({', '.join(juwazi)}) are already filled in and won't be changed by an upload.")
    return _book(sheet.subject_name, headers, rows, notes)


def read_score_sheet(data: bytes, sheet: ScoreSheetRead) -> tuple[list[SheetEntry], int, int, list[str]]:
    """(entries to save, students matched, Juwazi cells left alone, problems)."""
    columns: dict[str, tuple[str, ...]] = {
        "number": ("admission no", "admission number", "admission no.", "reg no", "student number", "candidate number"),
    }
    for c in sheet.columns:
        columns[f"col:{c.key}"] = (_norm(c.label),)
    parsed = _read(data, columns, {"number"})
    by_number = {(_norm(r.admission_no)): r for r in sheet.rows if r.admission_no}
    weights = {c.key: c.weight for c in sheet.columns}
    labels = {c.key: c.label for c in sheet.columns}
    entries: list[SheetEntry] = []
    problems: list[str] = []
    matched: set[str] = set()
    from_juwazi = 0
    for line, values in parsed.rows:
        number = _text(values.get("number"))
        row = by_number.get(_norm(number))
        if row is None:
            problems.append(f"Row {line}: no student with admission no {number or '(blank)'} in this class.")
            continue
        matched.add(str(row.student_id))
        for key, weight in weights.items():
            if f"col:{key}" not in values:
                continue
            try:
                value = _number(values[f"col:{key}"])
            except ValueError:
                problems.append(f"Row {line}: {row.name}'s {labels[key]} mark isn't a number.")
                continue
            if value is None:
                continue
            if row.cells[key].source == "juwazi":
                from_juwazi += 1
                continue
            if value < 0 or value > weight:
                problems.append(f"Row {line}: {row.name}'s {labels[key]} mark {value:g} is outside 0–{weight:g}.")
                continue
            entries.append(SheetEntry(student_id=row.student_id, component_key=key, value=value))
    return entries, len(matched), from_juwazi, problems


# ------------------------------------------------------------------ past results (schools)

PAST_HEADERS: list[str] = [
    "Admission no", "Session", "Term", "Year", "Class", "Subject", "Score", "Grade", "Position", "Class size",
]


def past_results_template() -> bytes:
    example: list[list[Cell]] = [
        ["SS-0042", "2021/2022", "First Term", 2021, "JSS1A", "Mathematics", 72, None, 3, 30],
        ["SS-0042", "2021/2022", "First Term", 2021, "JSS1A", "English Language", 65, None, 3, 30],
        ["SS-0042", "2021/2022", "Second Term", 2022, "JSS1A", "Mathematics", 78, "A1", 2, 30],
    ]
    notes = [
        "One row per subject per term. Rows with the same Admission no, Session and Term make one term's result.",
        "Score is the subject total out of 100. Leave Grade empty to use your grading scale.",
        "Year is the calendar year the term ran in; transcripts use it for the years a student asks for.",
        "Class, Grade, Position and Class size are optional. Position and Class size are per term (the same on every row of a term).",
        "Uploading a term that already exists for a student replaces it.",
        "Delete these example rows before uploading.",
    ]
    return _book("Past results", PAST_HEADERS, example, notes)


@dataclass
class PastRow:
    line: int
    number: str
    session_name: str
    term_name: str
    year: int
    class_name: str | None
    subject: str
    score: float
    grade: str | None
    position: int | None
    class_size: int | None


def read_past_results(data: bytes) -> tuple[list[PastRow], int, list[str]]:
    """(usable rows, rows read, problems)."""
    columns: dict[str, tuple[str, ...]] = {
        "number": ("admission no", "admission number", "admission no.", "reg no", "student number"),
        "session": ("session", "academic year"),
        "term": ("term", "semester"),
        "year": ("year",),
        "class": ("class",),
        "subject": ("subject",),
        "score": ("score", "total"),
        "grade": ("grade",),
        "position": ("position",),
        "class_size": ("class size", "number in class"),
    }
    parsed = _read(data, columns, {"number", "session", "term", "year", "subject", "score"})
    rows: list[PastRow] = []
    problems: list[str] = []
    for line, v in parsed.rows:
        number, session_name, term_name, subject = (
            _text(v.get("number")), _text(v.get("session")), _text(v.get("term")), _text(v.get("subject")),
        )
        if not (number and session_name and term_name and subject):
            problems.append(f"Row {line}: Admission no, Session, Term and Subject are all needed.")
            continue
        try:
            score = _number(v.get("score"))
            year = _number(v.get("year"))
            position = _number(v.get("position"))
            size = _number(v.get("class_size"))
        except ValueError:
            problems.append(f"Row {line}: Score, Year, Position and Class size must be numbers.")
            continue
        if score is None or not 0 <= score <= 100:
            problems.append(f"Row {line}: the score must be from 0 to 100.")
            continue
        if year is None or not 1950 <= year <= 2100:
            problems.append(f"Row {line}: the year must be a year like 2021.")
            continue
        rows.append(PastRow(
            line=line, number=number, session_name=session_name[:40], term_name=term_name[:40], year=int(year),
            class_name=_text(v.get("class"))[:40] or None, subject=subject[:80], score=score,
            grade=_text(v.get("grade"))[:5] or None,
            position=int(position) if position and position >= 1 else None,
            class_size=int(size) if size and size >= 1 else None,
        ))
    return rows, len(parsed.rows), problems


# ------------------------------------------------------------------ entered results (other organisations)

ENTERED_HEADERS: list[str] = ["Candidate no", "Title", "Subject", "Date", "Score", "Result"]


def entered_results_template() -> bytes:
    example: list[list[Cell]] = [
        ["CAND-0042", "Practical assessment: Module 3", "Data analysis", date(2025, 6, 14), 78, "Pass"],
        ["CAND-0042", "Final project", "Data analysis", date(2025, 7, 2), 64, None],
    ]
    notes = [
        "One row per result. Candidate no is the number you gave the candidate on Juwazi (admission or registration number).",
        "Score is a percentage (0 to 100). Result is optional: Pass or Fail.",
        "Dates can be typed as 2025-06-14 or 14/06/2025.",
        "Uploading a result with the same candidate, title and date as one already entered replaces it.",
        "Delete these example rows before uploading.",
    ]
    return _book("Results", ENTERED_HEADERS, example, notes)


@dataclass
class EnteredRow:
    line: int
    number: str
    title: str
    subject: str | None
    taken_on: date
    score: float
    passed: bool | None


def read_entered_results(data: bytes) -> tuple[list[EnteredRow], int, list[str]]:
    columns: dict[str, tuple[str, ...]] = {
        "number": ("candidate no", "candidate number", "admission no", "admission number", "reg no", "student number"),
        "title": ("title", "assessment", "exam"),
        "subject": ("subject", "course"),
        "date": ("date",),
        "score": ("score", "percentage"),
        "result": ("result", "pass/fail"),
    }
    parsed = _read(data, columns, {"number", "title", "date", "score"})
    rows: list[EnteredRow] = []
    problems: list[str] = []
    for line, v in parsed.rows:
        number, title = _text(v.get("number")), _text(v.get("title"))
        if not (number and title):
            problems.append(f"Row {line}: Candidate no and Title are both needed.")
            continue
        try:
            score = _number(v.get("score"))
            taken_on = _date(v.get("date"))
            passed = _bool(v.get("result"))
        except ValueError:
            problems.append(f"Row {line}: check the Score (a number), Date (e.g. 2025-06-14) and Result (Pass or Fail).")
            continue
        if score is None or not 0 <= score <= 100:
            problems.append(f"Row {line}: the score must be from 0 to 100.")
            continue
        if taken_on is None:
            problems.append(f"Row {line}: the date is needed.")
            continue
        rows.append(EnteredRow(
            line=line, number=number, title=title[:120], subject=_text(v.get("subject"))[:80] or None,
            taken_on=taken_on, score=score, passed=passed,
        ))
    return rows, len(parsed.rows), problems
