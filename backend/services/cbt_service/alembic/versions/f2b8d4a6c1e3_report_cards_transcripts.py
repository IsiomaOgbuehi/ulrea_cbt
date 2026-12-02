"""Term report cards and transcripts

Revision ID: f2b8d4a6c1e3
Revises: e7a3c9d1b5f2
Create Date: 2026-12-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f2b8d4a6c1e3"
down_revision: Union[str, Sequence[str], None] = "e7a3c9d1b5f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "report_settings",
        sa.Column("org_id", sa.Uuid(), primary_key=True),
        sa.Column("components", sa.JSON(), nullable=False),
        sa.Column("grades", sa.JSON(), nullable=False),
        sa.Column("show_position", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("require_approval", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("publish_on_approval", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("students_can_view", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("transcripts_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("transcript_source", sa.String(20), nullable=True),
        sa.Column("transcript_fee", sa.Float(), nullable=False, server_default="0"),
        sa.Column("transcript_currency", sa.String(3), nullable=False, server_default="NGN"),
        sa.Column("transcript_note", sa.String(500), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        _ts("updated_at", False),
    )

    op.create_table(
        "exam_report_links",
        sa.Column("exam_id", sa.Uuid(), sa.ForeignKey("exams.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("component_key", sa.String(20), nullable=False),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        _ts("updated_at", False),
    )
    op.create_index("ix_exam_report_links_org_id", "exam_report_links", ["org_id"])

    op.create_table(
        "score_entries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("term_id", sa.Uuid(), sa.ForeignKey("periods.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cohort_id", sa.Uuid(), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("component_key", sa.String(20), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        _ts("updated_at", False),
        sa.UniqueConstraint("term_id", "cohort_id", "subject_id", "student_id", "component_key", name="uq_score_entry"),
    )
    for c in ("org_id", "term_id", "cohort_id", "subject_id", "student_id"):
        op.create_index(f"ix_score_entries_{c}", "score_entries", [c])

    op.create_table(
        "report_batches",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("term_id", sa.Uuid(), sa.ForeignKey("periods.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cohort_id", sa.Uuid(), nullable=False),
        sa.Column("cohort_name", sa.String(), nullable=False, server_default=""),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("returned_note", sa.String(500), nullable=True),
        sa.Column("submitted_by", sa.Uuid(), nullable=True),
        _ts("submitted_at"),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        _ts("approved_at"),
        sa.Column("published_by", sa.Uuid(), nullable=True),
        _ts("published_at"),
        _ts("created_at", False),
        sa.UniqueConstraint("term_id", "cohort_id", name="uq_report_batch"),
    )
    for c in ("org_id", "term_id", "cohort_id", "status"):
        op.create_index(f"ix_report_batches_{c}", "report_batches", [c])

    op.create_table(
        "report_cards",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), sa.ForeignKey("report_batches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("teacher_comment", sa.String(300), nullable=True),
        sa.Column("principal_comment", sa.String(300), nullable=True),
        sa.Column("withheld", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("withheld_reason", sa.String(300), nullable=True),
        sa.Column("code", sa.String(20), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=True),
        _ts("updated_at", False),
        sa.UniqueConstraint("batch_id", "student_id", name="uq_report_card"),
    )
    op.create_index("ix_report_cards_code", "report_cards", ["code"], unique=True)
    for c in ("org_id", "batch_id", "student_id"):
        op.create_index(f"ix_report_cards_{c}", "report_cards", [c])

    op.create_table(
        "transcript_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("holder_name", sa.String(), nullable=False, server_default=""),
        sa.Column("from_year", sa.Integer(), nullable=False),
        sa.Column("to_year", sa.Integer(), nullable=False),
        sa.Column("purpose", sa.String(300), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("fee", sa.Float(), nullable=False, server_default="0"),
        sa.Column("currency", sa.String(3), nullable=False, server_default="NGN"),
        sa.Column("payment_reference", sa.String(64), nullable=True),
        _ts("paid_at"),
        sa.Column("paid_offline_by", sa.Uuid(), nullable=True),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        _ts("decided_at"),
        sa.Column("rejected_reason", sa.String(300), nullable=True),
        sa.Column("code", sa.String(20), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=True),
        sa.Column("revoked_reason", sa.String(300), nullable=True),
        _ts("created_at", False),
    )
    op.create_index("ix_transcript_requests_code", "transcript_requests", ["code"], unique=True)
    for c in ("org_id", "student_id", "status", "payment_reference"):
        op.create_index(f"ix_transcript_requests_{c}", "transcript_requests", [c])


def downgrade() -> None:
    op.drop_table("transcript_requests")
    op.drop_table("report_cards")
    op.drop_table("report_batches")
    op.drop_table("score_entries")
    op.drop_index("ix_exam_report_links_org_id", table_name="exam_report_links")
    op.drop_table("exam_report_links")
    op.drop_table("report_settings")
