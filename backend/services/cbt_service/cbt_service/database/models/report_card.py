"""
Term report cards and transcripts.

Report cards: an organisation sets the columns of its cards (e.g. CA 1 20, CA 2 20,
Exam 60) and a grading scale. An exam can count towards one column; marks taken
outside Juwazi are typed into score sheets. One batch per class (cohort) per term
moves draft -> pending_approval -> approved -> published. Publishing freezes a
snapshot of each card, so later changes never alter a published card.

Transcripts: a candidate asks for their record over a range of years; once any
fee is paid, staff issue it, freezing a snapshot.
"""
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import JSON, Boolean, Column, Date, DateTime, Float, Integer, String, UniqueConstraint
from sqlmodel import Field, SQLModel

# Batch statuses.
BATCH_DRAFT: str = "draft"
BATCH_PENDING: str = "pending_approval"
BATCH_APPROVED: str = "approved"
BATCH_PUBLISHED: str = "published"
BATCH_STATUSES: tuple[str, ...] = (BATCH_DRAFT, BATCH_PENDING, BATCH_APPROVED, BATCH_PUBLISHED)

# Transcript sources and request statuses.
SOURCE_REPORT_CARDS: str = "report_cards"
SOURCE_EXAMS: str = "exams"
TR_AWAITING_PAYMENT: str = "awaiting_payment"
TR_PENDING: str = "pending"
TR_ISSUED: str = "issued"
TR_REJECTED: str = "rejected"
TR_CANCELLED: str = "cancelled"
TR_REVOKED: str = "revoked"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(nullable: bool = True) -> Column[datetime]:
    return Column(DateTime(timezone=True), nullable=nullable)


class ReportSettings(SQLModel, table=True):
    """The organisation's report-card and transcript settings. No row = defaults."""
    __tablename__ = "report_settings"

    org_id: UUID = Field(primary_key=True)
    # [{"key": "ca1", "label": "CA 1", "weight": 20}, ...]; weights add up to 100.
    components: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # [{"grade": "A1", "min": 75, "remark": "Excellent"}, ...], highest first; the lowest starts at 0.
    grades: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    show_position: bool = Field(default=True)
    require_approval: bool = Field(default=True)       # off: sending a class approves it
    publish_on_approval: bool = Field(default=False)   # on: approving publishes straight away
    students_can_view: bool = Field(default=True)
    # Transcripts.
    transcripts_enabled: bool = Field(default=False)
    transcript_source: str | None = Field(default=None, sa_column=Column(String(20), nullable=True))  # None: by org type
    transcript_fee: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    transcript_currency: str = Field(default="NGN", sa_column=Column(String(3), nullable=False, server_default="NGN"))
    transcript_note: str | None = Field(default=None, sa_column=Column(String(500), nullable=True))
    transcript_printed_extra: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    transcript_processing_days: int = Field(default=5, sa_column=Column(Integer, nullable=False, server_default="5"))
    transcript_unofficial_view: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default="true"))
    # Email students when their report card is published.
    email_on_publish: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default="true"))
    updated_by: UUID | None = None
    updated_at: datetime = Field(default_factory=_now, sa_column=_ts(False))


class ExamReportLink(SQLModel, table=True):
    """The report-card column an exam counts towards (in its term and subject)."""
    __tablename__ = "exam_report_links"

    exam_id: UUID = Field(foreign_key="exams.id", primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    component_key: str = Field(sa_column=Column(String(20), nullable=False))
    updated_by: UUID | None = None
    updated_at: datetime = Field(default_factory=_now, sa_column=_ts(False))


class ScoreEntry(SQLModel, table=True):
    """A mark typed by a teacher for one column (marks not taken on Juwazi)."""
    __tablename__ = "score_entries"
    __table_args__ = (
        UniqueConstraint("term_id", "cohort_id", "subject_id", "student_id", "component_key", name="uq_score_entry"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    term_id: UUID = Field(foreign_key="periods.id", index=True, nullable=False)
    cohort_id: UUID = Field(index=True, nullable=False)
    subject_id: UUID = Field(index=True, nullable=False)
    student_id: UUID = Field(index=True, nullable=False)
    component_key: str = Field(sa_column=Column(String(20), nullable=False))
    value: float
    updated_by: UUID | None = None
    updated_at: datetime = Field(default_factory=_now, sa_column=_ts(False))


class ReportBatch(SQLModel, table=True):
    """One class's report cards for one term."""
    __tablename__ = "report_batches"
    __table_args__ = (UniqueConstraint("term_id", "cohort_id", name="uq_report_batch"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    term_id: UUID = Field(foreign_key="periods.id", index=True, nullable=False)
    cohort_id: UUID = Field(index=True, nullable=False)
    cohort_name: str = Field(default="")
    status: str = Field(default=BATCH_DRAFT, sa_column=Column(String(20), nullable=False, index=True))
    returned_note: str | None = Field(default=None, sa_column=Column(String(500), nullable=True))
    submitted_by: UUID | None = None
    submitted_at: datetime | None = Field(default=None, sa_column=_ts())
    approved_by: UUID | None = None
    approved_at: datetime | None = Field(default=None, sa_column=_ts())
    published_by: UUID | None = None
    published_at: datetime | None = Field(default=None, sa_column=_ts())
    created_at: datetime = Field(default_factory=_now, sa_column=_ts(False))


class ReportCard(SQLModel, table=True):
    """One student's card in a batch: comments, withholding, and (once published) its snapshot."""
    __tablename__ = "report_cards"
    __table_args__ = (UniqueConstraint("batch_id", "student_id", name="uq_report_card"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    batch_id: UUID = Field(foreign_key="report_batches.id", index=True, nullable=False)
    student_id: UUID = Field(index=True, nullable=False)
    teacher_comment: str | None = Field(default=None, sa_column=Column(String(300), nullable=True))
    principal_comment: str | None = Field(default=None, sa_column=Column(String(300), nullable=True))
    withheld: bool = Field(default=False)
    withheld_reason: str | None = Field(default=None, sa_column=Column(String(300), nullable=True))
    code: str | None = Field(default=None, sa_column=Column(String(20), nullable=True, unique=True, index=True))
    # Printed under the QR: needed on the verify page to see subject scores.
    access_code: str | None = Field(default=None, sa_column=Column(String(8), nullable=True))
    snapshot: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    updated_at: datetime = Field(default_factory=_now, sa_column=_ts(False))


class TranscriptRequest(SQLModel, table=True):
    """A candidate's request for a transcript, and (once issued) the transcript itself."""
    __tablename__ = "transcript_requests"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    student_id: UUID = Field(index=True, nullable=False)
    holder_name: str = Field(default="")
    from_year: int
    to_year: int
    purpose: str | None = Field(default=None, sa_column=Column(String(300), nullable=True))
    # Who it's for and how it's delivered.
    recipient_type: str = Field(default="self", sa_column=Column(String(20), nullable=False, server_default="self"))
    recipient_name: str | None = Field(default=None, sa_column=Column(String(120), nullable=True))
    recipient_email: str | None = Field(default=None, sa_column=Column(String(200), nullable=True))
    delivery: str = Field(default="digital", sa_column=Column(String(20), nullable=False, server_default="digital"))
    copies: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    status: str = Field(sa_column=Column(String(20), nullable=False, index=True))
    fee: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    currency: str = Field(default="NGN", sa_column=Column(String(3), nullable=False, server_default="NGN"))
    payment_reference: str | None = Field(default=None, sa_column=Column(String(64), nullable=True, index=True))
    paid_at: datetime | None = Field(default=None, sa_column=_ts())
    paid_offline_by: UUID | None = None           # staff who recorded a payment made at the school
    decided_by: UUID | None = None
    decided_at: datetime | None = Field(default=None, sa_column=_ts())
    rejected_reason: str | None = Field(default=None, sa_column=Column(String(300), nullable=True))
    code: str | None = Field(default=None, sa_column=Column(String(20), nullable=True, unique=True, index=True))
    snapshot: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    revoked_reason: str | None = Field(default=None, sa_column=Column(String(300), nullable=True))
    replaced_by_code: str | None = Field(default=None, sa_column=Column(String(20), nullable=True))
    # Sent with the transcript: needed on the verify page to see the grades.
    access_code: str | None = Field(default=None, sa_column=Column(String(8), nullable=True))
    created_at: datetime = Field(default_factory=_now, sa_column=_ts(False))


class PastResult(SQLModel, table=True):
    """A term's results entered by staff, e.g. from before the school used Juwazi.
    Shown on transcripts alongside published report cards, marked as entered."""
    __tablename__ = "past_results"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    student_id: UUID = Field(index=True, nullable=False)
    session_name: str = Field(sa_column=Column(String(40), nullable=False))
    term_name: str = Field(sa_column=Column(String(40), nullable=False))
    class_name: str | None = Field(default=None, sa_column=Column(String(40), nullable=True))
    year: int                                   # for the transcript's year range
    # [{"name": "Mathematics", "score": 72, "grade": "A1", "remark": "Excellent"}, ...]
    subjects: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    average: float | None = None
    position: int | None = None
    class_size: int | None = None
    created_by: UUID
    created_at: datetime = Field(default_factory=_now, sa_column=_ts(False))
    updated_at: datetime = Field(default_factory=_now, sa_column=_ts(False))


class EnteredResult(SQLModel, table=True):
    """A result from outside Juwazi (a practical, a project, an older module),
    entered by staff. Shown on exam-based transcripts, marked as entered."""
    __tablename__ = "entered_results"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    student_id: UUID = Field(index=True, nullable=False)
    title: str = Field(sa_column=Column(String(120), nullable=False))
    subject_name: str | None = Field(default=None, sa_column=Column(String(80), nullable=True))
    taken_on: date = Field(sa_column=Column(Date, nullable=False))
    score: float
    passed: bool | None = None
    created_by: UUID
    created_at: datetime = Field(default_factory=_now, sa_column=_ts(False))
