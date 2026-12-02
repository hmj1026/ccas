"""Add reminder_banners for dashboard payment-reminder banners.

Revision ID: c7e2a9d4b6f1
Revises: 076d4249c6f3

The scheduler writes one row per (bill, reminder kind) for ``ui_banner`` /
``both`` channels; the settings test endpoint writes a short-lived ``test``
row. ``/api/overview`` reads unexpired rows for unpaid bills.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c7e2a9d4b6f1"
down_revision: str | Sequence[str] | None = "076d4249c6f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reminder_banners",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("bill_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["bill_id"], ["bills.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("bill_id", "kind", name="uq_reminder_banner_bill_kind"),
    )
    op.create_index(
        "ix_reminder_banners_expires_at", "reminder_banners", ["expires_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_reminder_banners_expires_at", table_name="reminder_banners")
    op.drop_table("reminder_banners")
