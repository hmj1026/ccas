from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.shared.payment_rows import (
    PAYMENT_ROW_RULES,
    exclude_payment_rows_condition,
    is_payment_row,
)
from ccas.storage.models import Base, Bill, Transaction

PAYMENT_ROWS = (
    ("CATHAY", "本行自動扣繳"),
    ("ESUN", "感謝您辦理本行自動轉帳繳款！"),
    ("TAISHIN", "您的付款已收到，謝謝您！"),
    ("SINOPAC", "永豐自扣已入帳，謝謝！"),
)


@pytest.fixture
async def sqlite_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_known_negative_payment_rows_are_recognized(
    bank_code: str, merchant: str
) -> None:
    assert is_payment_row(bank_code, merchant, -1) is True


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_payment_row_requires_the_matching_bank_code(
    bank_code: str, merchant: str
) -> None:
    assert is_payment_row("CTBC", merchant, -1) is False


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_positive_amount_is_not_a_payment_row(bank_code: str, merchant: str) -> None:
    assert is_payment_row(bank_code, merchant, 1) is False


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_longer_merchant_text_is_not_a_payment_row(
    bank_code: str, merchant: str
) -> None:
    assert is_payment_row(bank_code, f"{merchant} 備註", -1) is False


def test_unknown_bank_and_unknown_payment_wording_are_not_payment_rows() -> None:
    assert is_payment_row("UNKNOWN", "本行自動扣繳", -1) is False
    assert is_payment_row("CATHAY", "本行自動扣款", -1) is False


def test_esun_wording_without_fullwidth_exclamation_is_not_a_payment_row() -> None:
    assert is_payment_row("ESUN", "感謝您辦理本行自動轉帳繳款", -1) is False


def test_surrounding_whitespace_is_trimmed_before_matching() -> None:
    assert is_payment_row("CATHAY", " \t本行自動扣繳\n", -1) is True


@pytest.mark.parametrize(
    ("bank_code", "merchant", "amount", "should_count"),
    (
        ("CATHAY", "本行自動扣繳", -30, False),
        ("CTBC", "本行自動扣繳", -30, True),
        ("CATHAY", "本行自動扣繳", 30, True),
        ("ESUN", "備註 感謝您辦理本行自動轉帳繳款！", -30, True),
        ("CATHAY", "\u3000\xa0本行自動扣繳\xa0\u3000", -30, False),
    ),
)
async def test_sql_condition_requires_bank_negative_amount_and_exact_merchant(
    sqlite_session: AsyncSession,
    bank_code: str,
    merchant: str,
    amount: int,
    should_count: bool,
) -> None:
    bill = Bill(
        bank_code=bank_code,
        billing_month="2026-06",
        total_amount=amount,
        due_date=date(2026, 7, 1),
    )
    sqlite_session.add(bill)
    await sqlite_session.flush()
    sqlite_session.add(
        Transaction(
            bill_id=bill.id,
            trans_date=date(2026, 6, 1),
            merchant=merchant,
            amount=amount,
        )
    )
    await sqlite_session.commit()

    stmt = (
        select(Transaction.id)
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(
            exclude_payment_rows_condition(
                Bill.bank_code, Transaction.merchant, Transaction.amount
            )
        )
    )
    row_id = (await sqlite_session.execute(stmt)).scalar_one_or_none()

    assert (row_id is not None) is should_count


@pytest.mark.parametrize(
    ("merchant", "amount", "expected"),
    (
        ("ＣＵＢＥＡｐｐ轉帳繳款", -4061, True),
        ("ＣＵＢＥＡｐｐ轉帳繳款", 4061, False),
        ("帳單分期轉出款", -30080, True),
        ("帳單分期轉出款 01/06", -30080, True),
        ("帳單分期轉出款", 30080, False),
        ("帳單分期 04/12", 2774, True),
        ("帳單分期 04/12", -2774, False),
        ("帳單分期利息 04/12", 125, False),
        ("商店甲", 156, False),
    ),
)
def test_cathay_balance_movement_rules(
    merchant: str, amount: int, expected: bool
) -> None:
    assert is_payment_row("CATHAY", merchant, amount) is expected


async def test_sql_condition_excludes_cathay_balance_movements_in_sum(
    sqlite_session: AsyncSession,
) -> None:
    bill = Bill(
        bank_code="CATHAY",
        billing_month="2025-03",
        total_amount=4476,
        due_date=date(2025, 4, 1),
    )
    sqlite_session.add(bill)
    await sqlite_session.flush()
    rows = [
        ("本行自動扣繳", -5968),
        ("ＣＵＢＥＡｐｐ轉帳繳款", -4061),
        ("帳單分期轉出款", -30080),
        ("帳單分期 04/12", 2774),
        ("帳單分期利息 04/12", 125),
        ("商店甲", 156),
        ("點數折抵＿商店甲", -46),
    ]
    sqlite_session.add_all(
        [
            Transaction(
                bill_id=bill.id,
                trans_date=date(2025, 3, 14),
                merchant=merchant,
                amount=amount,
            )
            for merchant, amount in rows
        ]
    )
    await sqlite_session.commit()

    stmt = (
        select(Transaction.merchant, Transaction.amount)
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(
            exclude_payment_rows_condition(
                Bill.bank_code, Transaction.merchant, Transaction.amount
            )
        )
    )
    included = (await sqlite_session.execute(stmt)).all()
    assert sum(amount for _, amount in included) == 125 + 156 - 46
    assert {merchant for merchant, _ in included} == {
        "帳單分期利息 04/12",
        "商店甲",
        "點數折抵＿商店甲",
    }


@pytest.mark.parametrize(
    ("merchant", "amount", "expected"),
    (
        ("帳單分期", 6226, True),
        (" 帳單分期\n", 6226, True),
        ("帳單分期本金", 6226, True),
        ("帳單分期", -6226, False),
        ("帳分利息", 150, False),
        ("帳單分期利息", 150, False),
        ("帳單分期利息 04/12", 150, False),
        ("退款-某商店", -109, False),
        ("商店甲", 109, False),
    ),
)
def test_ctbc_balance_movement_rules(
    merchant: str, amount: int, expected: bool
) -> None:
    assert is_payment_row("CTBC", merchant, amount) is expected


async def test_sql_condition_excludes_ctbc_installment_principal_in_sum(
    sqlite_session: AsyncSession,
) -> None:
    bill = Bill(
        bank_code="CTBC",
        billing_month="2018-06",
        total_amount=6267,
        due_date=date(2018, 6, 28),
    )
    sqlite_session.add(bill)
    await sqlite_session.flush()
    rows = [
        ("帳單分期", 6226),
        ("帳分利息", 150),
        ("退款", -109),
    ]
    sqlite_session.add_all(
        [
            Transaction(
                bill_id=bill.id,
                trans_date=date(2018, 5, 28),
                merchant=merchant,
                amount=amount,
            )
            for merchant, amount in rows
        ]
    )
    await sqlite_session.commit()

    stmt = (
        select(Transaction.merchant, Transaction.amount)
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(
            exclude_payment_rows_condition(
                Bill.bank_code, Transaction.merchant, Transaction.amount
            )
        )
    )
    included = (await sqlite_session.execute(stmt)).all()
    assert sum(amount for _, amount in included) == 150 - 109
    assert {merchant for merchant, _ in included} == {"帳分利息", "退款"}


_PARITY_MERCHANTS = (
    "帳單分期",
    " 帳單分期 ",
    "帳單分期入帳",
    "帳單分期01/06",
    "帳單分期X",
    "帳單分期利息",
    "帳單分期利",
    "帳分利息",
    "xx帳單分期",
    "帳單分期 04/12",
    "帳單分期利息 04/12",
    "帳單分期轉出款",
    "ＣＵＢＥＡｐｐ轉帳繳款",
    "本行自動扣繳",
    "繳款",
    "a%b",
    "a_b",
    "帳單分期X\nY",
)


@pytest.mark.parametrize("bank_code", tuple(PAYMENT_ROW_RULES))
async def test_python_and_sql_payment_row_parity(
    sqlite_session: AsyncSession, bank_code: str
) -> None:
    bill = Bill(
        bank_code=bank_code,
        billing_month="2026-06",
        total_amount=0,
        due_date=date(2026, 7, 1),
    )
    sqlite_session.add(bill)
    await sqlite_session.flush()

    cases = [
        (merchant, amount)
        for merchant in _PARITY_MERCHANTS
        for amount in (-100, 0, 100)
    ]
    sqlite_session.add_all(
        [
            Transaction(
                bill_id=bill.id,
                trans_date=date(2026, 6, 1),
                merchant=merchant,
                amount=amount,
            )
            for merchant, amount in cases
        ]
    )
    await sqlite_session.commit()

    stmt = (
        select(Transaction.merchant, Transaction.amount)
        .join(Bill, Transaction.bill_id == Bill.id)
        .where(
            exclude_payment_rows_condition(
                Bill.bank_code, Transaction.merchant, Transaction.amount
            )
        )
    )
    kept = set((await sqlite_session.execute(stmt)).all())

    for merchant, amount in cases:
        python_excluded = is_payment_row(bank_code, merchant, amount)
        sql_excluded = (merchant, amount) not in kept
        assert python_excluded is sql_excluded, (
            f"Parity mismatch for bank={bank_code!r}, "
            f"merchant={merchant!r}, amount={amount}: "
            f"python={python_excluded}, sql={sql_excluded}"
        )
