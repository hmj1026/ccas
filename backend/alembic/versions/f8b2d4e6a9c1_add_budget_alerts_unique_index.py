"""add unique index on budget_alerts(budget_id, period, threshold)

Revision ID: f8b2d4e6a9c1
Revises: e5a1c8d3b9f2
Create Date: 2026-12-27 17:30:00.000000

Enforce uniqueness on ``(budget_id, period_year_month, threshold_breached_percent)``
in ``budget_alerts`` so concurrent budget evaluations cannot insert duplicate
alert rows.

Before creating the unique index, any existing duplicate rows are deduplicated
idempotently, preferring rows that are already notified, acknowledged, or
delivery-claimed (tie-breaking on lowest ``id``). Uses ``CREATE UNIQUE INDEX
IF NOT EXISTS`` / ``DROP INDEX IF EXISTS`` without rebuilding ``budget_alerts``
so ``ix_budget_alerts_triggered_at_desc`` remains descending and half-run
upgrade/downgrade reruns are completely idempotent.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f8b2d4e6a9c1"
down_revision: str | Sequence[str] | None = "e5a1c8d3b9f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UNIQUE_INDEX_NAME = "uq_budget_alerts_budget_period_threshold"


def upgrade() -> None:
    # Any acknowledged duplicate acknowledges the group, so the surviving row
    # does not bring a dismissed banner back.
    op.execute(
        """
        UPDATE budget_alerts
        SET acknowledged_at = (
            SELECT MIN(dup.acknowledged_at)
            FROM budget_alerts AS dup
            WHERE dup.budget_id = budget_alerts.budget_id
              AND dup.period_year_month = budget_alerts.period_year_month
              AND dup.threshold_breached_percent
                  = budget_alerts.threshold_breached_percent
        )
        WHERE acknowledged_at IS NULL
        """
    )
    op.execute(
        """
        DELETE FROM budget_alerts
        WHERE id IN (
            SELECT id
            FROM (
                SELECT
                    id,
                    ROW_NUMBER() OVER (
                        PARTITION BY
                            budget_id,
                            period_year_month,
                            threshold_breached_percent
                        ORDER BY
                            notified DESC,
                            (acknowledged_at IS NOT NULL) DESC,
                            (delivery_claimed_at IS NOT NULL) DESC,
                            id ASC
                    ) AS rn
                FROM budget_alerts
            )
            WHERE rn > 1
        )
        """
    )
    op.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {_UNIQUE_INDEX_NAME} "
        "ON budget_alerts (budget_id, period_year_month, threshold_breached_percent)"
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {_UNIQUE_INDEX_NAME}")
