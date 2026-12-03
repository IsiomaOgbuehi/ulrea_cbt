"""
Badges: smaller achievements and activities (a perfect score, a set of exams
passed, a science fair, the school farm). Staff award them, or a rule awards
them automatically once results are visible. Each award has its own verify ID
(JZ-B-...) and keeps a snapshot of what it shows.
"""
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import JSON, Column, DateTime, Index, Integer, String, text
from sqlmodel import Field, SQLModel

KIND_MANUAL: str = "manual"
KIND_AUTO: str = "auto"

# Automatic rules (rule["type"]).
RULE_SCORE: str = "score"          # at least min_score% in `count` exams
RULE_PASS_ALL: str = "pass_all"    # pass every exam in exam_ids
RULE_FINISH: str = "finish"        # finish `count` exams (practice included)
RULE_TYPES: tuple[str, ...] = (RULE_SCORE, RULE_PASS_ALL, RULE_FINISH)

BADGE_LIVE: str = "live"
BADGE_ARCHIVED: str = "archived"

AWARD_ACTIVE: str = "active"
AWARD_REVOKED: str = "revoked"

SHAPES: tuple[str, ...] = ("hexagon", "circle", "shield", "ribbon")
ICONS: tuple[str, ...] = (
    "Star", "Trophy", "Medal", "Target", "Zap", "BookOpen", "FlaskConical", "Leaf", "Sprout", "Mic",
    "Calculator", "Globe", "Music", "Palette", "Heart", "HandHelping", "Lightbulb", "GraduationCap",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Badge(SQLModel, table=True):
    __tablename__ = "badges"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(index=True, nullable=False)
    name: str = Field(sa_column=Column(String(80), nullable=False))
    description: str = Field(default="", sa_column=Column(String(300), nullable=False, server_default=""))
    icon: str = Field(default="Star", sa_column=Column(String(30), nullable=False, server_default="Star"))
    shape: str = Field(default="hexagon", sa_column=Column(String(20), nullable=False, server_default="hexagon"))
    colour: str = Field(default="#1f4fd8", sa_column=Column(String(9), nullable=False, server_default="#1f4fd8"))
    # The organisation's own artwork instead of the icon and shape.
    image_url: str | None = Field(default=None, sa_column=Column(String(500), nullable=True))
    kind: str = Field(default=KIND_MANUAL, sa_column=Column(String(10), nullable=False, server_default="manual"))
    # Automatic badges: {"type": "score", "min_score": 80, "count": 3} / {"type": "pass_all", "exam_ids": [...]}
    # / {"type": "finish", "count": 10}. Empty for staff-awarded ones.
    rule: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False, server_default="{}"))
    status: str = Field(default=BADGE_LIVE, sa_column=Column(String(10), nullable=False, server_default="live", index=True))
    created_by: UUID | None = None
    created_at: datetime = Field(default_factory=_now, sa_column=Column(DateTime(timezone=True), nullable=False))
    updated_at: datetime = Field(default_factory=_now, sa_column=Column(DateTime(timezone=True), nullable=False))


class BadgeAward(SQLModel, table=True):
    __tablename__ = "badge_awards"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    code: str = Field(sa_column=Column(String(20), nullable=False, unique=True, index=True))
    org_id: UUID = Field(index=True, nullable=False)
    badge_id: UUID = Field(foreign_key="badges.id", index=True, nullable=False)
    student_id: UUID = Field(index=True, nullable=False)
    holder_name: str = Field(default="")
    note: str | None = Field(default=None, sa_column=Column(String(300), nullable=True))
    awarded_by: UUID | None = None          # None = earned automatically
    awarded_at: datetime = Field(default_factory=_now, sa_column=Column(DateTime(timezone=True), nullable=False))
    status: str = Field(default=AWARD_ACTIVE, sa_column=Column(String(10), nullable=False, server_default="active"))
    revoked_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    revoked_by: UUID | None = None
    revoked_reason: str | None = None
    verify_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    last_verified_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    # Badge name, description, look, criteria, organisation: frozen at award.
    snapshot: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))

    __table_args__ = (
        # One active award of a badge per student.
        Index("uq_badge_awards_active", "badge_id", "student_id", unique=True,
              postgresql_where=text("status = 'active'")),
    )
