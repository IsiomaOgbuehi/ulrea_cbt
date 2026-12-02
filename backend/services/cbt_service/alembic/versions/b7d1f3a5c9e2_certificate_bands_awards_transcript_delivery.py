"""Certificate bands and awards; transcript delivery, access codes and reissue

Revision ID: b7d1f3a5c9e2
Revises: a3c5e7f9b2d4
Create Date: 2026-12-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b7d1f3a5c9e2"
down_revision: Union[str, Sequence[str], None] = "a3c5e7f9b2d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("exam_certificate_rules", sa.Column("bands", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("certificates", sa.Column("band", sa.String(30), nullable=True))
    op.add_column("certificates", sa.Column("reason", sa.String(300), nullable=True))
    op.add_column("certificates", sa.Column("verify_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("certificates", sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("report_settings", sa.Column("transcript_printed_extra", sa.Float(), nullable=False, server_default="0"))
    op.add_column("report_settings", sa.Column("transcript_processing_days", sa.Integer(), nullable=False, server_default="5"))
    op.add_column("report_settings", sa.Column("transcript_unofficial_view", sa.Boolean(), nullable=False, server_default=sa.true()))

    op.add_column("report_cards", sa.Column("access_code", sa.String(8), nullable=True))

    op.add_column("transcript_requests", sa.Column("recipient_type", sa.String(20), nullable=False, server_default="self"))
    op.add_column("transcript_requests", sa.Column("recipient_name", sa.String(120), nullable=True))
    op.add_column("transcript_requests", sa.Column("recipient_email", sa.String(200), nullable=True))
    op.add_column("transcript_requests", sa.Column("delivery", sa.String(20), nullable=False, server_default="digital"))
    op.add_column("transcript_requests", sa.Column("copies", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("transcript_requests", sa.Column("replaced_by_code", sa.String(20), nullable=True))
    op.add_column("transcript_requests", sa.Column("access_code", sa.String(8), nullable=True))


def downgrade() -> None:
    for c in ("access_code", "replaced_by_code", "copies", "delivery", "recipient_email", "recipient_name", "recipient_type"):
        op.drop_column("transcript_requests", c)
    op.drop_column("report_cards", "access_code")
    for c in ("transcript_unofficial_view", "transcript_processing_days", "transcript_printed_extra"):
        op.drop_column("report_settings", c)
    for c in ("last_verified_at", "verify_count", "reason", "band"):
        op.drop_column("certificates", c)
    op.drop_column("exam_certificate_rules", "bands")
