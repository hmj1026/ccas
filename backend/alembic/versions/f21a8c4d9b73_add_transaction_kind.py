"""Persist canonical transaction classification.

Revision ID: f21a8c4d9b73
Revises: e91a72c4d608
Create Date: 2026-12-10 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from ccas.shared.payment_rows import classify_transaction

revision: str = "f21a8c4d9b73"
down_revision: str | Sequence[str] | None = "e91a72c4d608"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_columns = {
        column["name"] for column in inspector.get_columns("transactions")
    }
    existing_check_constraints = {
        constraint["name"]
        for constraint in inspector.get_check_constraints("transactions")
    }
    if (
        "kind" not in existing_columns
        or "ck_transactions_kind" not in existing_check_constraints
    ):
        with op.batch_alter_table("transactions") as batch_op:
            if "kind" not in existing_columns:
                batch_op.add_column(
                    sa.Column(
                        "kind",
                        sa.String(length=24),
                        nullable=False,
                        server_default=sa.text("'spending'"),
                    )
                )
            if "ck_transactions_kind" not in existing_check_constraints:
                batch_op.create_check_constraint(
                    "ck_transactions_kind",
                    "kind IN ('spending', 'payment', 'installment_principal')",
                )

    transactions = sa.table(
        "transactions",
        sa.column("id", sa.Integer()),
        sa.column("bill_id", sa.Integer()),
        sa.column("merchant", sa.Text()),
        sa.column("amount", sa.Integer()),
        sa.column("kind", sa.String(length=24)),
    )
    bills = sa.table(
        "bills",
        sa.column("id", sa.Integer()),
        sa.column("bank_code", sa.Text()),
    )
    rows = connection.execute(
        sa.select(
            transactions.c.id,
            bills.c.bank_code,
            transactions.c.merchant,
            transactions.c.amount,
            transactions.c.kind,
        ).join(bills, transactions.c.bill_id == bills.c.id)
    ).all()
    # This backfill snapshots the current rules; apply later changes with
    # `reclassify-transactions --apply`.
    ids_by_kind: dict[str, list[int]] = {}
    for row in rows:
        kind = classify_transaction(row.bank_code, row.merchant, row.amount)
        if row.kind != kind.value:
            ids_by_kind.setdefault(kind.value, []).append(row.id)

    row_id = sa.bindparam("_row_id")
    new_kind = sa.bindparam("_new_kind")
    update_kind = (
        transactions.update()
        .where(transactions.c.id == row_id)
        .where(transactions.c.kind != new_kind)
        .values(kind=new_kind)
    )
    for kind, transaction_ids in ids_by_kind.items():
        connection.execute(
            update_kind,
            [
                {"_row_id": transaction_id, "_new_kind": kind}
                for transaction_id in transaction_ids
            ],
        )


def downgrade() -> None:
    with op.batch_alter_table("transactions") as batch_op:
        batch_op.drop_constraint("ck_transactions_kind", type_="check")
        batch_op.drop_column("kind")
