from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

BatchStatus = Literal["not_started", "draft", "pending_approval", "approved", "published"]
TranscriptSource = Literal["report_cards", "exams"]
TranscriptStatus = Literal["awaiting_payment", "pending", "issued", "rejected", "cancelled", "revoked"]
Currency = Literal["NGN", "GHS", "KES", "ZAR", "USD"]


def _clean(v: str | None) -> str | None:
    return (v or "").strip() or None


class Component(BaseModel):
    key: str = Field(pattern=r"^[a-z0-9_]{1,20}$")
    label: str = Field(min_length=1, max_length=20)
    weight: float = Field(gt=0, le=100)


class GradeBand(BaseModel):
    grade: str = Field(min_length=1, max_length=5)
    min: float = Field(ge=0, le=100)
    remark: str = Field(default="", max_length=30)


class ReportSettingsRead(BaseModel):
    components: list[Component]
    grades: list[GradeBand]
    show_position: bool
    require_approval: bool
    publish_on_approval: bool
    students_can_view: bool
    email_on_publish: bool = True
    transcripts_enabled: bool
    transcript_source: TranscriptSource           # what's applied (set, or by organisation type)
    transcript_source_set: bool                   # False: following the organisation type
    transcript_fee: float
    transcript_currency: Currency
    transcript_note: str | None
    transcript_printed_extra: float
    transcript_processing_days: int
    transcript_unofficial_view: bool


class ReportSettingsUpdate(BaseModel):
    components: list[Component] = Field(min_length=1, max_length=8)
    grades: list[GradeBand] = Field(min_length=2, max_length=15)
    show_position: bool = True
    require_approval: bool = True
    publish_on_approval: bool = False
    students_can_view: bool = True
    email_on_publish: bool = True


class TranscriptSettingsUpdate(BaseModel):
    transcripts_enabled: bool
    transcript_source: TranscriptSource | None = None   # None: by organisation type
    transcript_fee: float = Field(default=0, ge=0, le=1_000_000)
    transcript_currency: Currency = "NGN"
    transcript_note: str | None = Field(default=None, max_length=500)
    transcript_printed_extra: float = Field(default=0, ge=0, le=1_000_000)    # per printed copy
    transcript_processing_days: int = Field(default=5, ge=1, le=60)
    transcript_unofficial_view: bool = True

    @field_validator("transcript_note")
    @classmethod
    def _note(cls, v: str | None) -> str | None:
        return _clean(v)


class ExamRef(BaseModel):
    id: UUID
    title: str


class TermRef(BaseModel):
    id: UUID
    name: str                        # "First Term · 2025/2026"


class ExamReportLinkRead(BaseModel):
    component_key: str | None
    components: list[Component]
    term_id: UUID | None             # None: the exam isn't set to a term (needed to count)
    term_name: str | None
    terms: list[TermRef]             # terms the exam can be set to


class ExamReportLinkUpdate(BaseModel):
    component_key: str | None = Field(default=None, max_length=20)
    # Also set the exam's term (allowed after approval: it only says which term
    # the exam belongs to). Not sent: the term is left as it is.
    term_id: UUID | None = None


class ClassRow(BaseModel):
    cohort_id: UUID
    cohort_name: str
    academic_year: str | None
    cohort_status: str
    batch_id: UUID | None
    status: BatchStatus
    published_at: datetime | None


class BatchAbilities(BaseModel):
    see_class: bool           # broadsheet, comments, cards
    comment: bool             # class teacher comments, send for approval
    approve: bool
    publish: bool


class SubjectSheetRef(BaseModel):
    subject_id: UUID
    name: str
    can_view: bool
    can_edit: bool
    has_marks: bool
    linked: dict[str, list[ExamRef]]     # column key -> exams counting towards it


class BatchRead(BaseModel):
    id: UUID
    term_id: UUID
    term_name: str
    session_name: str | None
    cohort_id: UUID
    cohort_name: str
    status: BatchStatus
    returned_note: str | None
    submitted_at: datetime | None
    approved_at: datetime | None
    published_at: datetime | None
    can: BatchAbilities
    components: list[Component]
    subjects: list[SubjectSheetRef]
    require_approval: bool
    publish_on_approval: bool
    show_position: bool


class EnsureBatch(BaseModel):
    term_id: UUID
    cohort_id: UUID


class SheetCell(BaseModel):
    value: int | None
    source: Literal["juwazi", "manual"] | None
    exam_percent: float | None = None     # the Juwazi result behind the mark


class SheetColumn(Component):
    linked_exams: list[ExamRef]


class SheetRow(BaseModel):
    student_id: UUID
    name: str
    admission_no: str | None
    cells: dict[str, SheetCell]
    total: int | None


class ScoreSheetRead(BaseModel):
    subject_id: UUID
    subject_name: str
    editable: bool
    columns: list[SheetColumn]
    rows: list[SheetRow]


class SheetEntry(BaseModel):
    student_id: UUID
    component_key: str = Field(max_length=20)
    value: float | None = Field(default=None, ge=0, le=100)


class ScoreSheetUpdate(BaseModel):
    entries: list[SheetEntry] = Field(max_length=5000)


class BroadsheetSubject(BaseModel):
    subject_id: UUID
    name: str
    class_average: float | None
    highest: int | None
    lowest: int | None


class BroadsheetRow(BaseModel):
    student_id: UUID
    name: str
    admission_no: str | None
    totals: dict[str, int | None]        # subject id -> total (None: not taken)
    total: int
    average: float | None
    position: int | None
    provisional: bool
    withheld: bool
    teacher_comment: str | None
    principal_comment: str | None


class Broadsheet(BaseModel):
    subjects: list[BroadsheetSubject]
    rows: list[BroadsheetRow]
    class_size: int
    class_average: float | None
    missing_teacher_comments: int
    missing_principal_comments: int


class CommentEntry(BaseModel):
    student_id: UUID
    teacher_comment: str | None = Field(default=None, max_length=300)
    principal_comment: str | None = Field(default=None, max_length=300)


class CommentsUpdate(BaseModel):
    """Only the fields sent are changed (send "" or null to clear)."""
    comments: list[CommentEntry] = Field(max_length=500)


class NoteRequest(BaseModel):
    note: str = Field(min_length=3, max_length=500)


class WithholdRequest(BaseModel):
    student_id: UUID
    reason: str = Field(min_length=3, max_length=300)


class CardSubject(BaseModel):
    name: str
    marks: dict[str, int | None]
    total: int
    grade: str
    remark: str
    position: int | None
    class_average: float | None
    highest: int | None
    lowest: int | None


class CardOrg(BaseModel):
    name: str
    logo_url: str | None = None


class CardStudent(BaseModel):
    id: UUID
    name: str
    admission_no: str | None


class DocSignatory(BaseModel):
    name: str
    role: str = ""
    signature_url: str | None = None


class ReportCardDoc(BaseModel):
    """A report card: what's printed, and (once published) the frozen snapshot."""
    code: str | None
    org: CardOrg
    student: CardStudent
    class_name: str
    term_name: str
    session_name: str | None
    components: list[Component]
    grades: list[GradeBand]
    subjects: list[CardSubject]
    total: int
    average: float | None
    position: int | None                 # None when the school hides positions
    class_size: int
    class_average: float | None
    teacher_comment: str | None
    principal_comment: str | None
    provisional: bool
    published_at: datetime | None
    signatory: DocSignatory | None = None    # the principal's signature, once published
    access_code: str | None = None           # printed under the QR (only on the holder's and staff copies)


class MyReportCard(BaseModel):
    batch_id: UUID
    term_name: str
    session_name: str | None
    class_name: str
    published_at: datetime | None
    withheld: bool
    card: ReportCardDoc | None           # None when withheld


class ReportCardSummary(BaseModel):
    """What anyone with the ID sees. Subject scores need the code printed on the card."""
    code: str
    holder_name: str
    org: CardOrg
    class_name: str
    term_name: str
    session_name: str | None
    average: float | None
    position: int | None
    class_size: int
    subjects: int
    published_at: datetime | None


class PublicReportCard(BaseModel):
    status: Literal["valid", "withdrawn"]
    summary: ReportCardSummary | None
    card: ReportCardDoc | None           # only with the right access code


class UnlockRequest(BaseModel):
    access_code: str = Field(min_length=4, max_length=12)


# ------------------------------------------------------------------ transcripts

class TranscriptOptions(BaseModel):
    enabled: bool
    fee: float                           # per copy
    printed_extra: float                 # per printed copy
    processing_days: int
    unofficial_view: bool
    currency: Currency
    note: str | None
    org_name: str
    first_year: int | None               # earliest year with records
    last_year: int | None


Recipient = Literal["self", "institution"]
Delivery = Literal["digital", "printed"]


class TranscriptRequestCreate(BaseModel):
    from_year: int = Field(ge=1950, le=2100)
    to_year: int = Field(ge=1950, le=2100)
    purpose: str | None = Field(default=None, max_length=300)
    recipient_type: Recipient = "self"
    recipient_name: str | None = Field(default=None, max_length=120)
    recipient_email: str | None = Field(default=None, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    delivery: Delivery = "digital"
    copies: int = Field(default=1, ge=1, le=5)

    @field_validator("recipient_name", "recipient_email")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        return _clean(v)

    @field_validator("purpose")
    @classmethod
    def _purpose(cls, v: str | None) -> str | None:
        return _clean(v)


class TranscriptTermRow(BaseModel):
    term_name: str
    class_name: str
    subjects: list[CardSubject]
    average: float | None
    position: int | None
    class_size: int | None
    code: str | None                     # the report card's ID
    entered: bool = False                # entered by staff (e.g. before the school used Juwazi)


class TranscriptSession(BaseModel):
    session_name: str
    terms: list[TranscriptTermRow]
    average: float | None                # mean of the term averages


class TranscriptExamRow(BaseModel):
    date: datetime | None
    exam_title: str
    subject_name: str | None
    score: float
    passed: bool | None
    certificate_code: str | None
    entered: bool = False                # entered by staff, not taken on Juwazi


class TranscriptDoc(BaseModel):
    code: str | None
    org: CardOrg
    student: CardStudent
    source: TranscriptSource
    from_year: int
    to_year: int
    sessions: list[TranscriptSession]
    exams: list[TranscriptExamRow]
    overall_average: float | None
    issued_at: datetime | None
    signatory: DocSignatory | None = None
    unofficial: bool = False             # the student's own view: no ID, watermarked


class TranscriptRequestRead(BaseModel):
    id: UUID
    student_id: UUID
    holder_name: str
    admission_no: str | None = None
    from_year: int
    to_year: int
    purpose: str | None
    status: TranscriptStatus
    fee: float
    currency: Currency
    paid_at: datetime | None
    paid_offline: bool
    rejected_reason: str | None
    revoked_reason: str | None
    code: str | None
    created_at: datetime
    decided_at: datetime | None
    recipient_type: Recipient = "self"
    recipient_name: str | None = None
    recipient_email: str | None = None
    delivery: Delivery = "digital"
    copies: int = 1
    replaced_by_code: str | None = None
    access_code: str | None = None       # for the holder and staff only
    due_by: date | None = None           # being prepared: when it should be ready
    overdue: bool = False


class TranscriptRequestDetail(TranscriptRequestRead):
    document: TranscriptDoc | None       # issued: the snapshot; staff before issuing: a preview


class TranscriptPage(BaseModel):
    items: list[TranscriptRequestRead]
    total: int
    page: int
    page_size: int
    total_pages: int


class CheckoutRead(BaseModel):
    checkout_url: str


class ReasonRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


class TranscriptSummary(BaseModel):
    """What anyone with the ID sees. The grades need the access code sent with the transcript."""
    code: str
    holder_name: str
    org: CardOrg
    from_year: int
    to_year: int
    sessions: list[str]                  # sessions covered
    exams: int                           # exam results listed (organisations without report cards)
    issued_at: datetime | None


class PublicTranscript(BaseModel):
    status: Literal["valid", "revoked"]
    revoked_reason: str | None
    replaced_by_code: str | None = None
    summary: TranscriptSummary
    document: TranscriptDoc | None       # only with the right access code


# ------------------------------------------------------------------ results entered by staff

class PastSubject(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    score: float = Field(ge=0, le=100)
    grade: str | None = Field(default=None, max_length=5)     # None: from the grading scale
    remark: str | None = Field(default=None, max_length=30)


class PastResultIn(BaseModel):
    session_name: str = Field(min_length=1, max_length=40)    # "2021/2022"
    term_name: str = Field(min_length=1, max_length=40)       # "First Term"
    class_name: str | None = Field(default=None, max_length=40)
    year: int = Field(ge=1950, le=2100)
    subjects: list[PastSubject] = Field(min_length=1, max_length=40)
    position: int | None = Field(default=None, ge=1, le=5000)
    class_size: int | None = Field(default=None, ge=1, le=5000)


class PastResultRead(PastResultIn):
    id: UUID
    student_id: UUID
    average: float | None
    updated_at: datetime


class EnteredResultIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    subject_name: str | None = Field(default=None, max_length=80)
    taken_on: date
    score: float = Field(ge=0, le=100)
    passed: bool | None = None


class EnteredResultRead(EnteredResultIn):
    id: UUID
    student_id: UUID
    created_at: datetime


class UploadPreview(BaseModel):
    """What a spreadsheet would do (or did, when applied)."""
    rows: int                    # data rows read
    students: int                # students matched
    records: int                 # results to add or replace
    replaced: int                # of which replace an existing one
    problems: list[str]          # rows that can't be used, and why
    applied: bool


class ScoreUploadPreview(BaseModel):
    entries: list[SheetEntry]    # marks to save (send them to the score sheet)
    matched: int                 # students found in the class
    from_juwazi: int             # cells left alone because the mark comes from a Juwazi exam
    problems: list[str]
