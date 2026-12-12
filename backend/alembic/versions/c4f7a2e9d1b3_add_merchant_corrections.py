"""add merchant corrections

Revision ID: c4f7a2e9d1b3
Revises: b8e5d2c41f07
Create Date: 2026-12-12 12:00:00.000000

merchant-corrections（#250 第 4 項，見
``docs/adr/0006-merchant-corrections-applied-at-parse-time.md``）：

- ``merchant_corrections``：某銀行某段解析商家文字應改為哪個商家名稱；
  ``(bank_code, parsed_text)`` 唯一，``parsed_text <> corrected_text``。
- ``transactions.parsed_merchant``：nullable，只在套用更正的交易保存解析商家
  文字。以 SQLite 原生 ``ADD COLUMN`` 加入，不重建 ``transactions``（重建會
  移除它的 ``updated_at`` trigger）。

downgrade：先把套用更正的交易 ``merchant`` 改回 ``parsed_merchant``，再移除
欄位與資料表，讓降版後的資料庫只保留解析商家文字。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4f7a2e9d1b3"
down_revision: str | Sequence[str] | None = "b8e5d2c41f07"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "merchant_corrections" not in inspector.get_table_names():
        op.create_table(
            "merchant_corrections",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("bank_code", sa.Text(), nullable=False),
            sa.Column("parsed_text", sa.Text(), nullable=False),
            sa.Column("corrected_text", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "bank_code",
                "parsed_text",
                name="uq_merchant_corrections_bank_parsed_text",
            ),
            sa.CheckConstraint(
                "parsed_text <> corrected_text",
                name="ck_merchant_corrections_changes_text",
            ),
        )
    # Same pattern as classification_rules: refresh updated_at on Core-style
    # bulk UPDATE, which bypasses the ORM onupdate. Outside the table guard:
    # SQLite DDL is not transactional, so a run that stopped after creating the
    # table must still get its trigger when it is run again.
    op.execute(
        """
        CREATE TRIGGER IF NOT EXISTS merchant_corrections_updated_at_trigger
        AFTER UPDATE ON merchant_corrections
        FOR EACH ROW
        WHEN NEW.updated_at = OLD.updated_at
        BEGIN
          UPDATE merchant_corrections
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = NEW.id;
        END;
        """
    )

    transaction_columns = {
        column["name"] for column in inspector.get_columns("transactions")
    }
    if "parsed_merchant" not in transaction_columns:
        op.add_column(
            "transactions", sa.Column("parsed_merchant", sa.Text(), nullable=True)
        )


def downgrade() -> None:
    # Each step checks what is left, so a downgrade that stopped half way can
    # be run again. The stored corrections themselves are not kept: upgrading
    # again starts with an empty table.
    inspector = sa.inspect(op.get_bind())
    transaction_columns = {
        column["name"] for column in inspector.get_columns("transactions")
    }
    if "parsed_merchant" in transaction_columns:
        op.execute(
            "UPDATE transactions SET merchant = parsed_merchant "
            "WHERE parsed_merchant IS NOT NULL"
        )
        op.drop_column("transactions", "parsed_merchant")
    op.execute("DROP TRIGGER IF EXISTS merchant_corrections_updated_at_trigger")
    op.execute("DROP TABLE IF EXISTS merchant_corrections")
