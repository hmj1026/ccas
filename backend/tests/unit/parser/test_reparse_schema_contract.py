"""Pin every Bill/Transaction column and child table against force re-parse.

Forced re-parse deletes and rebuilds a Bill and its Transactions
(``ccas.parser.staging.write_parsed_statement``). Four past bugs (#103, #278,
#283, #286) happened because user-editable or delivery-tracking state lived on
``Bill``, ``Transaction``, or a child table and was silently dropped when
rebuilding.

When adding a column to ``Bill`` or ``Transaction``, or adding a child table
with a foreign key to ``bills.id`` or ``transactions.id``, classify it here and
update ``_BillRebuildSnapshot`` / ``_delete_existing_bill`` in
``backend/src/ccas/parser/staging.py`` accordingly.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.parser.result import ForeignCurrencyBalance, ParseResult, TransactionItem
from ccas.parser.staging import StatementWriteOutcome, write_parsed_statement
from ccas.storage.models import (
    Base,
    Bill,
    BillForeignBalance,
    PaymentReminder,
    ReminderBanner,
    ReminderChannel,
    ReminderSetting,
    StagedAttachment,
    Transaction,
)
from ccas.storage.write_transaction import write_transaction

# Columns preserved across a forced re-parse by _BillRebuildSnapshot
# (is_paid and is_notified when total_amount and due_date are unchanged).
_BILL_COLUMNS_CARRIED = frozenset({"is_paid", "is_notified"})

# Columns derived fresh from the re-parsed statement or database defaults.
_BILL_COLUMNS_REBUILT = frozenset(
    {
        "id",
        "bank_code",
        "billing_month",
        "total_amount",
        "min_payment",
        "closing_date",
        "due_date",
        "due_date_estimated",
        "file_path",
        "created_at",
        "parse_method",
        "parse_confidence",
        "needs_review",
        "review_reasons",
    }
)

# Transaction columns preserved across a forced re-parse by _BillRebuildSnapshot.
_TRANSACTION_COLUMNS_CARRIED = frozenset(
    {
        "manual_category_override",
        "category",
        "note",
        "tags",
        "merchant_alias",
    }
)

# Transaction columns derived fresh from the re-parsed statement or DB defaults.
_TRANSACTION_COLUMNS_REBUILT = frozenset(
    {
        "id",
        "bill_id",
        "trans_date",
        "posting_date",
        "merchant",
        "parsed_merchant",
        "amount",
        "kind",
        "currency",
        "original_amount",
        "card_last4",
        "installment_current",
        "installment_total",
        "created_at",
        "updated_at",
    }
)

# Child tables with a FK to bills.id / transactions.id whose rows are carried
# across a forced re-parse (reminder_settings always; confirmed
# payment_reminders when total_amount and due_date are unchanged).
_CHILD_TABLES_CARRIED = frozenset({"reminder_settings", "payment_reminders"})

# Child tables with a FK to bills.id / transactions.id that are cleared and
# rebuilt (or regenerated later by the scheduler, as with reminder_banners).
_CHILD_TABLES_REBUILT = frozenset(
    {
        "transactions",
        "bill_foreign_balances",
        "reminder_banners",
    }
)


def _child_tables_referencing_bill_or_transaction() -> set[str]:
    return {
        name
        for name, table in Base.metadata.tables.items()
        if any(
            fk.column.table.name in {"bills", "transactions"}
            for fk in table.foreign_keys
        )
    }


def test_every_bill_column_is_classified_for_force_reparse() -> None:
    assert _BILL_COLUMNS_CARRIED.isdisjoint(_BILL_COLUMNS_REBUILT)
    actual = {col.name for col in Bill.__table__.columns}
    expected = _BILL_COLUMNS_CARRIED | _BILL_COLUMNS_REBUILT
    unclassified = sorted(actual - expected)
    stale = sorted(expected - actual)
    assert not unclassified, (
        "Unclassified Bill column(s) for force re-parse: "
        f"{unclassified}. Update _BillRebuildSnapshot in "
        "backend/src/ccas/parser/staging.py if the column must survive a "
        "forced re-parse, then classify it in "
        "backend/tests/unit/parser/test_reparse_schema_contract.py."
    )
    assert not stale, (
        f"Removed Bill column(s) still listed in re-parse contract: {stale}."
    )


def test_every_transaction_column_is_classified_for_force_reparse() -> None:
    assert _TRANSACTION_COLUMNS_CARRIED.isdisjoint(_TRANSACTION_COLUMNS_REBUILT)
    actual = {col.name for col in Transaction.__table__.columns}
    expected = _TRANSACTION_COLUMNS_CARRIED | _TRANSACTION_COLUMNS_REBUILT
    unclassified = sorted(actual - expected)
    stale = sorted(expected - actual)
    assert not unclassified, (
        "Unclassified Transaction column(s) for force re-parse: "
        f"{unclassified}. Update _BillRebuildSnapshot in "
        "backend/src/ccas/parser/staging.py if the column must survive a "
        "forced re-parse, then classify it in "
        "backend/tests/unit/parser/test_reparse_schema_contract.py."
    )
    assert not stale, (
        f"Removed Transaction column(s) still listed in re-parse contract: {stale}."
    )


def test_every_bill_child_table_is_classified_for_force_reparse() -> None:
    assert _CHILD_TABLES_CARRIED.isdisjoint(_CHILD_TABLES_REBUILT)
    actual = _child_tables_referencing_bill_or_transaction()
    expected = _CHILD_TABLES_CARRIED | _CHILD_TABLES_REBUILT
    unclassified = sorted(actual - expected)
    stale = sorted(expected - actual)
    assert not unclassified, (
        "Unclassified child table(s) referencing bills/transactions: "
        f"{unclassified}. Update _delete_existing_bill and _BillRebuildSnapshot "
        "in backend/src/ccas/parser/staging.py, then classify each table in "
        "backend/tests/unit/parser/test_reparse_schema_contract.py."
    )
    assert not stale, (
        f"Removed child table(s) still listed in re-parse contract: {stale}."
    )


@pytest.mark.asyncio
async def test_force_reparse_honors_classified_columns_and_child_tables(
    db_session: AsyncSession,
) -> None:
    """Exercise force re-parse with every carried column and all 5 child tables."""
    await db_session.execute(text("PRAGMA foreign_keys = ON"))

    attachment = StagedAttachment(
        bank_code="ESUN",
        gmail_message_id="msg-reparse-contract",
        gmail_attachment_id="att-reparse-contract",
        message_date=datetime(2026, 4, 20, tzinfo=UTC),
        original_filename="esun-2026-04.pdf",
        staged_path="ESUN/esun-2026-04.pdf",
        status="decrypted",
    )
    db_session.add(attachment)
    await db_session.commit()

    parsed = ParseResult(
        bank_code="ESUN",
        billing_month="2026-04",
        total_amount=1500,
        due_date=date(2026, 5, 15),
        foreign_balances=(
            ForeignCurrencyBalance(
                currency="JPY",
                total_amount=Decimal("6000"),
                min_payment=None,
            ),
        ),
        transactions=(
            TransactionItem(
                trans_date=date(2026, 4, 10),
                merchant="TEST SHOP",
                amount=1500,
            ),
        ),
    )

    async with write_transaction(db_session):
        await db_session.refresh(attachment)
        first = await write_parsed_statement(
            db_session,
            attachment,
            parsed,
            file_path="ESUN/esun-2026-04.pdf",
            force=False,
        )
    assert first is StatementWriteOutcome.CREATED

    bill = (
        await db_session.execute(
            select(Bill).where(
                Bill.bank_code == "ESUN", Bill.billing_month == "2026-04"
            )
        )
    ).scalar_one()
    bill.is_paid = True
    bill.is_notified = True

    txn = (
        await db_session.execute(
            select(Transaction).where(Transaction.bill_id == bill.id)
        )
    ).scalar_one()
    txn.manual_category_override = True
    txn.category = "餐飲"
    txn.note = "保留備註"
    txn.tags = ["tag-keep"]
    txn.merchant_alias = "常用別名"

    sent_at = datetime(2026, 5, 12, 1, 0, tzinfo=UTC)
    db_session.add_all(
        [
            ReminderSetting(
                bill_id=bill.id,
                days_before=[5],
                channel=ReminderChannel.BOTH,
            ),
            PaymentReminder(
                bill_id=bill.id,
                reminder_type="3_days_before",
                sent_at=sent_at,
                delivery_claimed_at=None,
            ),
            ReminderBanner(
                bill_id=bill.id,
                kind="scheduled",
                expires_at=datetime.now(UTC) + timedelta(days=3),
            ),
        ]
    )
    await db_session.commit()

    async with write_transaction(db_session):
        await db_session.refresh(attachment)
        second = await write_parsed_statement(
            db_session,
            attachment,
            parsed,
            file_path="ESUN/esun-2026-04.pdf",
            force=True,
        )
    assert second is StatementWriteOutcome.REBUILT

    rebuilt = (
        await db_session.execute(
            select(Bill).where(
                Bill.bank_code == "ESUN", Bill.billing_month == "2026-04"
            )
        )
    ).scalar_one()
    assert rebuilt.is_paid is True
    assert rebuilt.is_notified is True

    rebuilt_txn = (
        await db_session.execute(
            select(Transaction).where(Transaction.bill_id == rebuilt.id)
        )
    ).scalar_one()
    assert rebuilt_txn.manual_category_override is True
    assert rebuilt_txn.category == "餐飲"
    assert rebuilt_txn.note == "保留備註"
    assert rebuilt_txn.tags == ["tag-keep"]
    assert rebuilt_txn.merchant_alias == "常用別名"

    setting = await db_session.get(ReminderSetting, rebuilt.id)
    assert setting is not None
    assert setting.days_before == [5]
    assert setting.channel == ReminderChannel.BOTH

    reminders = (
        (
            await db_session.execute(
                select(PaymentReminder).where(PaymentReminder.bill_id == rebuilt.id)
            )
        )
        .scalars()
        .all()
    )
    assert [(r.reminder_type, r.delivery_claimed_at) for r in reminders] == [
        ("3_days_before", None)
    ]

    foreign_balances = (
        (
            await db_session.execute(
                select(BillForeignBalance).where(
                    BillForeignBalance.bill_id == rebuilt.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert [fb.currency for fb in foreign_balances] == ["JPY"]

    banners = (
        (
            await db_session.execute(
                select(ReminderBanner).where(ReminderBanner.bill_id == rebuilt.id)
            )
        )
        .scalars()
        .all()
    )
    assert banners == []
