"""Terms acceptance on users; organisations' confirmation of parental consent

Revision ID: c1d7a4e9f2b6
Revises: e4a8c1f6b2d9
Create Date: 2026-11-29
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c1d7a4e9f2b6"
down_revision: Union[str, Sequence[str], None] = "e4a8c1f6b2d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("terms_accepted_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.add_column(
        "organizations", sa.Column("parental_consent_confirmed_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("organizations", "parental_consent_confirmed_at")
    op.drop_column("users", "terms_accepted_at")
