"""Persist outstanding notification claims separately from delivery."""

import sqlalchemy as sa

from alembic import op

revision = "076d4249c6f3"
down_revision = "a8c3f1d7e520"
branch_labels = None
depends_on = None

_CLAIMS = (
    ("payment_reminders", "delivery_claimed_at"),
    ("budget_alerts", "delivery_claimed_at"),
    ("staged_attachments", "failure_delivery_claimed_at"),
)


def upgrade() -> None:
    for table, column in _CLAIMS:
        op.add_column(table, sa.Column(column, sa.DateTime(), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    for table, column in _CLAIMS:
        pending = conn.scalar(
            sa.text(f"SELECT 1 FROM {table} WHERE {column} IS NOT NULL LIMIT 1")
        )
        if pending:
            raise RuntimeError(
                "Resolve all outstanding notification claims before downgrade"
            )
    for table, column in reversed(_CLAIMS):
        op.drop_column(table, column)
