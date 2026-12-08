from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.shared.payment_rows import exclude_payment_rows_condition, is_payment_row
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
        ("CATHAY", "備註 本行自動扣繳", -30, True),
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
