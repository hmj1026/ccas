"""Add nullable Bill minimum-payment and closing-date columns.

Revision ID: e91a72c4d608
Revises: c7e2a9d4b6f1

No backfill is performed, so existing rows stay NULL. Plain ``drop_column`` is
safe because these columns have no index or trigger.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "e91a72c4d608"
down_revision = "c7e2a9d4b6f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bills", sa.Column("min_payment", sa.Integer(), nullable=True))
    op.add_column("bills", sa.Column("closing_date", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("bills", "closing_date")
    op.drop_column("bills", "min_payment")
