"""Add bill_foreign_balances table for multi-currency statement balances.

Revision ID: a9c4e7f2b1d8
Revises: f21a8c4d9b73
Create Date: 2026-12-11 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a9c4e7f2b1d8"
down_revision: str | Sequence[str] | None = "f21a8c4d9b73"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bill_foreign_balances",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("bill_id", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("total_amount", sa.Text(), nullable=False),
        sa.Column("min_payment", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["bill_id"], ["bills.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "bill_id",
            "currency",
            name="uq_bill_foreign_balances_bill_currency",
        ),
        sa.CheckConstraint(
            "currency != 'TWD'",
            name="ck_bill_foreign_balances_non_twd",
        ),
    )
    op.create_index(
        "ix_bill_foreign_balances_bill_id",
        "bill_foreign_balances",
        ["bill_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_bill_foreign_balances_bill_id",
        table_name="bill_foreign_balances",
    )
    op.drop_table("bill_foreign_balances")
