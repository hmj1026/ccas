"""allow a bill without a due date

Revision ID: b8e5d2c41f07
Revises: a9c4e7f2b1d8
Create Date: 2026-12-12 00:00:00.000000

bill-without-due-date（#261）：銀行印出「無需繳款」、應繳金額 <= 0 且仍有消費交易
的帳單，是沒有繳費截止日的信用卡帳單（建立時即為已繳，見
``docs/adr/0005-bill-without-due-date.md``）。``bills.due_date`` 改為可為 NULL。

SQLite 無法直接 ALTER COLUMN，故以 batch 模式重建 ``bills``；既有索引（含
``is_paid = 0`` 等 partial index）由 batch 依 reflection 重建。

downgrade：NULL 無法放回 NOT NULL 欄位，先將這些帳單的 ``due_date`` 回填為帳單月份
的最後一天再改回 NOT NULL。這些帳單皆為已繳，回填日期不會產生付款提醒。
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b8e5d2c41f07"
down_revision: str | Sequence[str] | None = "a9c4e7f2b1d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("bills") as batch_op:
        batch_op.alter_column("due_date", existing_type=sa.Date(), nullable=True)


def downgrade() -> None:
    op.execute(
        "UPDATE bills "
        "SET due_date = date(billing_month || '-01', '+1 month', '-1 day') "
        "WHERE due_date IS NULL"
    )
    with op.batch_alter_table("bills") as batch_op:
        batch_op.alter_column("due_date", existing_type=sa.Date(), nullable=False)
