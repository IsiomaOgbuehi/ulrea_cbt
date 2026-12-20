from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

Trigger = Literal["off", "manual", "on_release"]
Template = Literal["classic", "modern", "minimal"]
# "upload": the organisation's own artwork (see CertificateDesign.upload).
ShownTemplate = Literal["classic", "modern", "minimal", "upload"]
CandidateState = Literal["eligible", "below", "awaiting_marking", "missed", "issued"]


class Signatory(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    role: str = Field(default="", max_length=80)
    signature_url: str | None = Field(default=None, max_length=600)


class CertificateSettingsRead(BaseModel):
    template: Template
    accent_colour: str | None
    signatories: list[Signatory]
    default_trigger: Trigger
    default_valid_for_months: int | None
    show_score_on_verify: bool
    design_id: UUID | None = None            # default uploaded design (wins over template)
    email_on_issue: bool = True
    number_pattern: str | None = None        # e.g. "GMC-{YYYY}-{SEQ:4}"
    number_next: int = 1                     # what {SEQ} gives the next certificate


class CertificateSettingsUpdate(BaseModel):
    template: Template
    accent_colour: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    signatories: list[Signatory] = Field(default_factory=list, max_length=3)
    default_trigger: Trigger = "off"
    default_valid_for_months: int | None = Field(default=None, ge=1, le=120)
    show_score_on_verify: bool = True
    design_id: UUID | None = None
    email_on_issue: bool = True
    number_pattern: str | None = Field(default=None, max_length=60)


class Band(BaseModel):
    label: str = Field(min_length=1, max_length=30)      # "Distinction"
    min: float = Field(ge=0, le=100)                     # from this score (percent)


class CertificateRuleRead(BaseModel):
    trigger: Trigger
    min_score: float | None              # as set on the exam (None = pass mark)
    effective_min_score: float | None    # what's applied (None: no pass mark and no minimum)
    pass_mark: float | None              # the exam's, in percent
    title: str | None
    template: Template | None
    design_id: UUID | None = None
    valid_for_months: int | None
    uses_org_default: bool               # no rule saved on this exam yet
    results_visible: bool                # automatic issuing waits for results to be shown
    bands: list[Band] = []               # highest first; when set they replace the minimum


class CertificateRuleUpdate(BaseModel):
    trigger: Trigger
    min_score: float | None = Field(default=None, ge=0, le=100)
    title: str | None = Field(default=None, max_length=120)
    template: Template | None = None
    design_id: UUID | None = None
    valid_for_months: int | None = Field(default=None, ge=1, le=120)
    bands: list[Band] = Field(default_factory=list, max_length=5)

    @field_validator("title")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return (v or "").strip() or None


class CertificateBrief(BaseModel):
    id: UUID
    code: str
    status: Literal["valid", "revoked"]
    issued_at: datetime
    expires_at: datetime | None
    expired: bool


class CertificateCandidate(BaseModel):
    student_id: UUID
    name: str
    score: float | None
    state: CandidateState
    band: str | None = None
    certificate: CertificateBrief | None = None


class ExamCertificateRead(BaseModel):
    rule: CertificateRuleRead
    candidates: list[CertificateCandidate]


class IssueRequest(BaseModel):
    # None: everyone who qualifies and doesn't have one yet.
    student_ids: list[UUID] | None = Field(default=None, max_length=5000)


class IssueResult(BaseModel):
    issued: int
    skipped: int


class CertificateRow(BaseModel):
    id: UUID
    code: str
    student_id: UUID
    holder_name: str
    title: str
    exam_id: UUID | None
    exam_title: str | None
    score: float | None
    issued_at: datetime
    expires_at: datetime | None
    status: Literal["valid", "revoked"]
    expired: bool
    revoked_reason: str | None
    band: str | None = None
    kind: Literal["exam", "award"] = "exam"
    verify_count: int = 0
    number: str | None = None


class CertificatePage(BaseModel):
    items: list[CertificateRow]
    total: int
    page: int
    page_size: int
    total_pages: int


class RevokeRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


class PublicOrg(BaseModel):
    name: str
    logo_url: str | None = None


DesignFieldName = Literal[
    "holder_name", "title", "achievement", "exam_title", "reason", "score", "band", "issue_date", "expiry_date",
    "code", "number", "org_name", "signatory", "signature", "logo", "qr", "custom",
]


class DesignField(BaseModel):
    """One thing Juwazi fills in, placed on the artwork. Positions are % of the page."""
    field: DesignFieldName
    x: float = Field(ge=0, le=100)              # centre, across
    y: float = Field(ge=0, le=100)              # centre, down
    w: float = Field(ge=2, le=100)              # box width
    size: float = Field(default=2, ge=0.4, le=10)   # text size, % of the page width
    colour: str = Field(default="#1f2937", pattern=r"^#[0-9a-fA-F]{6}$")
    font: Literal["serif", "sans", "script"] = "sans"
    weight: Literal[400, 700] = 400
    align: Literal["left", "center", "right"] = "center"
    index: int = Field(default=0, ge=0, le=2)   # which signatory, for signatory / signature
    text: str | None = Field(default=None, max_length=400)   # your own text; may hold {short codes} and line breaks


class UploadedArt(BaseModel):
    background_url: str
    width: int
    height: int
    fields: list[DesignField]


class CertificateDesign(BaseModel):
    template: ShownTemplate
    accent_colour: str | None = None
    signatories: list[Signatory] = Field(default_factory=list)
    upload: UploadedArt | None = None


class PublicCertificate(BaseModel):
    """What anyone with the link sees, from the snapshot taken at issue."""
    code: str
    status: Literal["valid", "revoked", "expired"]
    holder_name: str
    title: str
    exam_title: str | None
    subject_name: str | None
    score: float | None              # None when the issuer hides scores
    passed_label: str | None         # "Pass" when the score is hidden
    issued_at: datetime
    expires_at: datetime | None
    revoked_reason: str | None
    replaced_by_code: str | None
    org: PublicOrg
    design: CertificateDesign
    kind: Literal["exam", "award"] = "exam"
    band: str | None = None              # "Distinction" when the exam uses bands
    reason: str | None = None            # awards: what it's for
    number: str | None = None            # the school's own number, if it numbers certificates


class MyCertificate(PublicCertificate):
    id: UUID
    exam_id: UUID | None


class AwardRequest(BaseModel):
    """A certificate not tied to an exam (a prize, service, attendance...)."""
    title: str = Field(min_length=1, max_length=120)          # "Best in Mathematics"
    reason: str = Field(min_length=1, max_length=300)         # "for the highest mark in SS2, 2025/2026"
    student_ids: list[UUID] = Field(min_length=1, max_length=2000)
    template: Template | None = None
    design_id: UUID | None = None
    valid_for_months: int | None = Field(default=None, ge=1, le=120)

    @field_validator("title", "reason")
    @classmethod
    def _trim(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Required.")
        return v


# ------------------------------------------------------------ uploaded designs

class DesignWrite(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    background_url: str = Field(min_length=1, max_length=500)
    width: int = Field(ge=200, le=20000)
    height: int = Field(ge=200, le=20000)
    fields: list[DesignField] = Field(min_length=1, max_length=40)

    @field_validator("name")
    @classmethod
    def _trim(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Required.")
        return v


class DesignRead(UploadedArt):
    id: UUID
    name: str
    archived: bool
    in_use: int            # exams using it (and 1 if it's the default)
    created_at: datetime
    updated_at: datetime


class ArtworkUpload(BaseModel):
    url: str
    width: int
    height: int
