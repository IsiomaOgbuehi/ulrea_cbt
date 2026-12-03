"""
Certificates: an exam's certificate rule, the organisation's certificate
settings, and the certificates issued.

An issued certificate keeps a snapshot of everything it shows (holder, exam,
score, design, signatures, organisation), so later edits to the exam, the
settings or a person's name never change a certificate already issued.
"""
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import JSON, Boolean, Column, DateTime, Index, Integer, String, text
from sqlmodel import Field, SQLModel

# Rule triggers (stored as these strings).
TRIGGER_OFF: str = "off"
TRIGGER_MANUAL: str = "manual"             # staff issue from the exam's Certificate tab
TRIGGER_ON_RELEASE: str = "on_release"     # issued once a qualifying result is visible to the candidate
TRIGGERS: tuple[str, ...] = (TRIGGER_OFF, TRIGGER_MANUAL, TRIGGER_ON_RELEASE)

TEMPLATES: tuple[str, ...] = ("classic", "modern", "minimal")

STATUS_VALID: str = "valid"
STATUS_REVOKED: str = "revoked"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ExamCertificateRule(SQLModel, table=True):
    """Whether and how an exam awards certificates. No row = the organisation's default."""
    __tablename__ = "exam_certificate_rules"

    exam_id: UUID = Field(foreign_key="exams.id", primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    trigger: str = Field(default=TRIGGER_OFF, sa_column=Column(String(20), nullable=False))
    # Minimum score in percent; None = the exam's pass mark.
    min_score: float | None = None
    # Printed title; None = "Certificate of Achievement".
    title: str | None = None
    # None = the organisation's default design.
    template: str | None = Field(default=None, sa_column=Column(String(20), nullable=True))
    # The organisation's own uploaded design (wins over `template`).
    design_id: UUID | None = Field(default=None, foreign_key="certificate_designs.id")
    # None = never expires.
    valid_for_months: int | None = None
    # Bands instead of one minimum: [{"label": "Distinction", "min": 75}, ...]. Empty = pass mark / minimum.
    bands: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    updated_by: UUID | None = None
    updated_at: datetime = Field(default_factory=_now, sa_column=Column(DateTime(timezone=True), nullable=False))


class CertificateSettings(SQLModel, table=True):
    """Organisation-wide certificate defaults and branding."""
    __tablename__ = "certificate_settings"

    org_id: UUID = Field(primary_key=True)
    template: str = Field(default="classic", sa_column=Column(String(20), nullable=False, server_default="classic"))
    accent_colour: str | None = Field(default=None, sa_column=Column(String(9), nullable=True))   # "#1f4fd8"
    # [{ "name": str, "role": str, "signature_url": str | None }], at most 3.
    signatories: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # Rule for exams that have none of their own.
    default_trigger: str = Field(default=TRIGGER_OFF, sa_column=Column(String(20), nullable=False, server_default="off"))
    default_valid_for_months: int | None = None
    # Off: the public verify page shows pass/merit, not the score.
    show_score_on_verify: bool = Field(default=True)
    # Default uploaded design (wins over `template`).
    design_id: UUID | None = Field(default=None, foreign_key="certificate_designs.id")
    # Email students their certificates and badges.
    email_on_issue: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, server_default="true"))
    # The school's own printed number, e.g. "GMC-{YYYY}-{SEQ:4}". None = none.
    number_pattern: str | None = Field(default=None, sa_column=Column(String(60), nullable=True))
    # Last {SEQ} used; incremented atomically when issuing.
    number_seq: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    updated_at: datetime = Field(default_factory=_now, sa_column=Column(DateTime(timezone=True), nullable=False))


class Certificate(SQLModel, table=True):
    __tablename__ = "certificates"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    # Public verify ID, e.g. JZ-C-7K3M-Q9P2. Permanent once issued.
    code: str = Field(sa_column=Column(String(20), nullable=False, unique=True, index=True))
    org_id: UUID = Field(index=True, nullable=False)
    student_id: UUID = Field(index=True, nullable=False)
    exam_id: UUID | None = Field(default=None, foreign_key="exams.id", index=True)
    title: str
    holder_name: str = Field(default="", index=True)   # also in the snapshot; a column for searching
    score: float | None = None                  # percent, at the time of issue
    issued_by: UUID | None = None               # None = issued automatically
    issued_at: datetime = Field(default_factory=_now, sa_column=Column(DateTime(timezone=True), nullable=False))
    expires_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    status: str = Field(default=STATUS_VALID, sa_column=Column(String(20), nullable=False, index=True))
    revoked_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    revoked_by: UUID | None = None
    revoked_reason: str | None = None
    replaced_by: UUID | None = None             # the reissued certificate
    band: str | None = Field(default=None, sa_column=Column(String(30), nullable=True))     # e.g. "Distinction"
    # Awards not tied to an exam (a prize, service, attendance): what it's for.
    reason: str | None = Field(default=None, sa_column=Column(String(300), nullable=True))
    # Checks of the public verify page.
    verify_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    last_verified_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    # The school's own number from its pattern (also in the snapshot).
    number: str | None = Field(default=None, sa_column=Column(String(60), nullable=True))
    # Everything the certificate shows, frozen at issue.
    snapshot: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))

    __table_args__ = (
        Index("uq_certificates_org_number", "org_id", "number", unique=True,
              postgresql_where=text("number IS NOT NULL")),
    )


class CertificateDesign(SQLModel, table=True):
    """The organisation's own certificate artwork with Juwazi's fields placed on it."""
    __tablename__ = "certificate_designs"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    name: str = Field(sa_column=Column(String(80), nullable=False))
    background_url: str = Field(sa_column=Column(String(500), nullable=False))
    # Pixel size of the artwork: gives the page's shape.
    width: int
    height: int
    # [{ field, x, y, w, size, colour, font, weight, align, text? }]: positions in % of the page.
    fields: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # Archived: not offered for new certificates; issued ones keep showing it.
    archived: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default="false"))
    created_by: UUID | None = None
    created_at: datetime = Field(default_factory=_now, sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(default_factory=_now, sa_column=Column(DateTime(timezone=True), nullable=False))
