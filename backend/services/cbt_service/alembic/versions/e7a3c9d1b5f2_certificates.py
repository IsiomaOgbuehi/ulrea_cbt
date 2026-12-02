"""Certificates: exam rules, organisation settings, issued certificates

Revision ID: e7a3c9d1b5f2
Revises: d4f7b2a9e3c1
Create Date: 2026-12-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e7a3c9d1b5f2"
down_revision: Union[str, Sequence[str], None] = "d4f7b2a9e3c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "exam_certificate_rules",
        sa.Column("exam_id", sa.Uuid(), sa.ForeignKey("exams.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("trigger", sa.String(20), nullable=False),
        sa.Column("min_score", sa.Float(), nullable=True),
        sa.Column("title", sa.String(), nullable=True),
        sa.Column("template", sa.String(20), nullable=True),
        sa.Column("valid_for_months", sa.Integer(), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_exam_certificate_rules_org_id", "exam_certificate_rules", ["org_id"])

    op.create_table(
        "certificate_settings",
        sa.Column("org_id", sa.Uuid(), primary_key=True),
        sa.Column("template", sa.String(20), nullable=False, server_default="classic"),
        sa.Column("accent_colour", sa.String(9), nullable=True),
        sa.Column("signatories", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False,
                  server_default=sa.text("'[]'")),
        sa.Column("default_trigger", sa.String(20), nullable=False, server_default="off"),
        sa.Column("default_valid_for_months", sa.Integer(), nullable=True),
        sa.Column("show_score_on_verify", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "certificates",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("code", sa.String(20), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("exam_id", sa.Uuid(), sa.ForeignKey("exams.id", ondelete="SET NULL"), nullable=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("holder_name", sa.String(), nullable=False, server_default=""),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("issued_by", sa.Uuid(), nullable=True),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="valid"),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.Uuid(), nullable=True),
        sa.Column("revoked_reason", sa.String(), nullable=True),
        sa.Column("replaced_by", sa.Uuid(), nullable=True),
        sa.Column("snapshot", postgresql.JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False,
                  server_default=sa.text("'{}'")),
    )
    op.create_index("ix_certificates_code", "certificates", ["code"], unique=True)
    op.create_index("ix_certificates_org_id", "certificates", ["org_id"])
    op.create_index("ix_certificates_student_id", "certificates", ["student_id"])
    op.create_index("ix_certificates_exam_id", "certificates", ["exam_id"])
    op.create_index("ix_certificates_status", "certificates", ["status"])
    op.create_index("ix_certificates_holder_name", "certificates", ["holder_name"])
    # The register lists newest first within an organisation.
    op.create_index("ix_certificates_org_issued", "certificates", ["org_id", "issued_at"])


def downgrade() -> None:
    op.drop_table("certificates")
    op.drop_table("certificate_settings")
    op.drop_index("ix_exam_certificate_rules_org_id", table_name="exam_certificate_rules")
    op.drop_table("exam_certificate_rules")
