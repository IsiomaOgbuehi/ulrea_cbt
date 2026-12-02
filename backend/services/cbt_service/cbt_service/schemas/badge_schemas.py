from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from cbt_service.schemas.certificate_schemas import PublicOrg

Shape = Literal["hexagon", "circle", "shield", "ribbon"]
Icon = Literal[
    "Star", "Trophy", "Medal", "Target", "Zap", "BookOpen", "FlaskConical", "Leaf", "Sprout", "Mic",
    "Calculator", "Globe", "Music", "Palette", "Heart", "HandHelping", "Lightbulb", "GraduationCap",
]
Kind = Literal["manual", "auto"]
RuleType = Literal["score", "pass_all", "finish"]


class BadgeRule(BaseModel):
    """score: at least min_score% in `count` exams. pass_all: pass every exam in exam_ids.
    finish: finish `count` exams (practice included)."""
    type: RuleType
    min_score: float | None = Field(default=None, ge=1, le=100)
    count: int | None = Field(default=None, ge=1, le=500)
    exam_ids: list[UUID] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _complete(self) -> "BadgeRule":
        if self.type == "score" and (self.min_score is None or self.count is None):
            raise ValueError("Give a score and how many exams.")
        if self.type == "finish" and self.count is None:
            raise ValueError("Give how many exams.")
        if self.type == "pass_all" and not self.exam_ids:
            raise ValueError("Choose the exams.")
        return self


class BadgeLook(BaseModel):
    name: str
    description: str
    icon: Icon
    shape: Shape
    colour: str
    image_url: str | None = None


class BadgeWrite(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=300)
    icon: Icon = "Star"
    shape: Shape = "hexagon"
    colour: str = Field(default="#1f4fd8", pattern=r"^#[0-9a-fA-F]{6}$")
    image_url: str | None = Field(default=None, max_length=500)
    kind: Kind = "manual"
    rule: BadgeRule | None = None

    @field_validator("name", "description")
    @classmethod
    def _trim(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _rule_for_auto(self) -> "BadgeWrite":
        if not self.name:
            raise ValueError("Give the badge a name.")
        if self.kind == "auto" and self.rule is None:
            raise ValueError("Automatic badges need a rule.")
        if self.kind == "manual":
            self.rule = None
        return self


class BadgeRead(BadgeLook):
    id: UUID
    kind: Kind
    rule: BadgeRule | None
    criteria: str               # the rule in words
    status: Literal["live", "archived"]
    awarded: int                # active awards
    created_at: datetime


class AwardBadgesRequest(BaseModel):
    student_ids: list[UUID] = Field(min_length=1, max_length=2000)
    note: str | None = Field(default=None, max_length=300)

    @field_validator("note")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return (v or "").strip() or None


class AwardResult(BaseModel):
    awarded: int
    skipped: int        # already have it, or not a student here


class BackAwardPreview(BaseModel):
    qualifying: int     # candidates who already meet the rule and don't have it
    awarded: int        # 0 until applied


class BadgeAwardRow(BaseModel):
    id: UUID
    code: str
    badge_id: UUID
    badge: BadgeLook
    student_id: UUID
    holder_name: str
    note: str | None
    automatic: bool
    awarded_at: datetime
    status: Literal["active", "revoked"]
    revoked_reason: str | None
    verify_count: int


class BadgeAwardPage(BaseModel):
    items: list[BadgeAwardRow]
    total: int
    page: int
    page_size: int
    total_pages: int


class PublicBadge(BaseModel):
    code: str
    status: Literal["active", "revoked"]
    holder_name: str
    badge: BadgeLook
    criteria: str
    note: str | None
    automatic: bool
    awarded_at: datetime
    revoked_reason: str | None
    org: PublicOrg


class BadgeProgress(BaseModel):
    badge: BadgeLook
    badge_id: UUID
    criteria: str
    value: int
    target: int


class MyBadges(BaseModel):
    earned: list[PublicBadge]
    working_towards: list[BadgeProgress]


class BadgeImageUpload(BaseModel):
    url: str
