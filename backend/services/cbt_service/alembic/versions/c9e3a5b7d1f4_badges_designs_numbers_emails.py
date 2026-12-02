"""Badges, uploaded certificate designs, certificate numbers, email settings

Revision ID: c9e3a5b7d1f4
Revises: b7d1f3a5c9e2
Create Date: 2026-12-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c9e3a5b7d1f4"
down_revision: Union[str, Sequence[str], None] = "b7d1f3a5c9e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "certificate_designs",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("org_id", UUID, nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("background_url", sa.String(500), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("fields", sa.JSON(), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_by", UUID, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_certificate_designs_org_id", "certificate_designs", ["org_id"])

    op.add_column("certificate_settings", sa.Column("design_id", UUID, sa.ForeignKey("certificate_designs.id"), nullable=True))
    op.add_column("certificate_settings", sa.Column("email_on_issue", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("certificate_settings", sa.Column("number_pattern", sa.String(60), nullable=True))
    op.add_column("certificate_settings", sa.Column("number_seq", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("exam_certificate_rules", sa.Column("design_id", UUID, sa.ForeignKey("certificate_designs.id"), nullable=True))
    op.add_column("certificates", sa.Column("number", sa.String(60), nullable=True))
    op.create_index(
        "uq_certificates_org_number", "certificates", ["org_id", "number"], unique=True,
        postgresql_where=sa.text("number IS NOT NULL"),
    )

    op.add_column("report_settings", sa.Column("email_on_publish", sa.Boolean(), nullable=False, server_default=sa.true()))

    op.create_table(
        "badges",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("org_id", UUID, nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("description", sa.String(300), nullable=False, server_default=""),
        sa.Column("icon", sa.String(30), nullable=False, server_default="Star"),
        sa.Column("shape", sa.String(20), nullable=False, server_default="hexagon"),
        sa.Column("colour", sa.String(9), nullable=False, server_default="#1f4fd8"),
        sa.Column("image_url", sa.String(500), nullable=True),
        sa.Column("kind", sa.String(10), nullable=False, server_default="manual"),
        sa.Column("rule", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("status", sa.String(10), nullable=False, server_default="live"),
        sa.Column("created_by", UUID, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_badges_org_id", "badges", ["org_id"])
    op.create_index("ix_badges_status", "badges", ["status"])

    op.create_table(
        "badge_awards",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("code", sa.String(20), nullable=False),
        sa.Column("org_id", UUID, nullable=False),
        sa.Column("badge_id", UUID, sa.ForeignKey("badges.id"), nullable=False),
        sa.Column("student_id", UUID, nullable=False),
        sa.Column("holder_name", sa.String(), nullable=False, server_default=""),
        sa.Column("note", sa.String(300), nullable=True),
        sa.Column("awarded_by", UUID, nullable=True),
        sa.Column("awarded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="active"),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", UUID, nullable=True),
        sa.Column("revoked_reason", sa.String(), nullable=True),
        sa.Column("verify_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=False),
    )
    op.create_index("ix_badge_awards_code", "badge_awards", ["code"], unique=True)
    op.create_index("ix_badge_awards_org_id", "badge_awards", ["org_id"])
    op.create_index("ix_badge_awards_badge_id", "badge_awards", ["badge_id"])
    op.create_index("ix_badge_awards_student_id", "badge_awards", ["student_id"])
    op.create_index(
        "uq_badge_awards_active", "badge_awards", ["badge_id", "student_id"], unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    op.drop_table("badge_awards")
    op.drop_table("badges")
    op.drop_column("report_settings", "email_on_publish")
    op.drop_index("uq_certificates_org_number", table_name="certificates")
    op.drop_column("certificates", "number")
    op.drop_column("exam_certificate_rules", "design_id")
    for c in ("number_seq", "number_pattern", "email_on_issue", "design_id"):
        op.drop_column("certificate_settings", c)
    op.drop_table("certificate_designs")
