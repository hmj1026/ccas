"""restore updated_at triggers and budget alert index

Revision ID: d6e8f0a2b4c6
Revises: c4f7a2e9d1b3
Create Date: 2026-12-12 14:00:00.000000

SQLite batch 重建移除了 transactions 與 budgets 的 updated_at trigger，並將
budget_alerts 的 triggered_at DESC 索引重建為升冪。恢復原始 trigger 與
降冪索引，不重建資料表。

降版移除這兩個 trigger 並還原升冪索引，回到此遷移之前的狀態。
"""

from collections.abc import Sequence

from alembic import op

revision: str = "d6e8f0a2b4c6"
down_revision: str | Sequence[str] | None = "c4f7a2e9d1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS transactions_updated_at_trigger
        AFTER UPDATE ON transactions
        FOR EACH ROW
        WHEN NEW.updated_at = OLD.updated_at
        BEGIN
          UPDATE transactions
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = NEW.id;
        END;
        """
    )
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS budgets_updated_at_trigger
        AFTER UPDATE ON budgets
        FOR EACH ROW
        WHEN NEW.updated_at = OLD.updated_at
        BEGIN
          UPDATE budgets
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = NEW.id;
        END;
        """
    )
    op.execute("DROP INDEX IF EXISTS ix_budget_alerts_triggered_at_desc")
    op.execute(
        "CREATE INDEX ix_budget_alerts_triggered_at_desc "
        "ON budget_alerts (triggered_at DESC)"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS transactions_updated_at_trigger")
    op.execute("DROP TRIGGER IF EXISTS budgets_updated_at_trigger")
    op.execute("DROP INDEX IF EXISTS ix_budget_alerts_triggered_at_desc")
    op.execute(
        "CREATE INDEX ix_budget_alerts_triggered_at_desc "
        "ON budget_alerts (triggered_at)"
    )
