"""Category spending statistics shared by the web analytics and Telegram bot.

One SQLite dataset covers refunds (negative amounts net within a category),
uncategorized transactions, a transaction dated outside its billing month,
and a category that only appears in the previous month.
"""

from __future__ import annotations

from datetime import date

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.bot.queries import fetch_category_summary
from ccas.constants import DEFAULT_CATEGORY
from ccas.services.category_spending import category_totals, category_totals_by_month
from ccas.shared.payment_rows import TransactionKind
from ccas.storage.models import BankConfig, Bill, Transaction
from tests.integration.conftest import auth_headers

MONTH = "2026-03"
PREVIOUS = "2026-02"


async def _seed(session: AsyncSession) -> None:
    session.add(BankConfig(bank_code="CTBC", bank_name="中國信託", gmail_filter="x"))
    march = Bill(
        bank_code="CTBC",
        billing_month=MONTH,
        total_amount=9999,
        due_date=date(2026, 4, 15),
    )
    february = Bill(
        bank_code="CTBC",
        billing_month=PREVIOUS,
        total_amount=8888,
        due_date=date(2026, 3, 15),
    )
    session.add_all([march, february])
    await session.flush()
    session.add_all(
        [
            # March statement: 餐飲 nets a refund; one row dated in February.
            Transaction(
                bill_id=march.id,
                trans_date=date(2026, 3, 2),
                merchant="餐廳",
                amount=1200,
                category="餐飲",
            ),
            Transaction(
                bill_id=march.id,
                trans_date=date(2026, 3, 5),
                merchant="餐廳退款",
                amount=-200,
                category="餐飲",
            ),
            Transaction(
                bill_id=march.id,
                trans_date=date(2026, 2, 27),
                merchant="捷運",
                amount=300,
                category="交通",
            ),
            Transaction(
                bill_id=march.id,
                trans_date=date(2026, 3, 9),
                merchant="未知商店",
                amount=500,
                category=None,
            ),
            # February statement: 旅遊 appears only in the previous month.
            Transaction(
                bill_id=february.id,
                trans_date=date(2026, 2, 3),
                merchant="飯店",
                amount=4000,
                category="旅遊",
            ),
            Transaction(
                bill_id=february.id,
                trans_date=date(2026, 2, 4),
                merchant="餐廳",
                amount=800,
                category="餐飲",
            ),
        ]
    )
    await session.commit()


EXPECTED_MARCH = [("餐飲", 1000), (DEFAULT_CATEGORY, 500), ("交通", 300)]


async def test_category_totals_for_billing_month(db_session: AsyncSession) -> None:
    await _seed(db_session)

    assert await category_totals(db_session, month=MONTH) == EXPECTED_MARCH


async def test_category_totals_by_year_and_all_time(db_session: AsyncSession) -> None:
    await _seed(db_session)

    expected = [("旅遊", 4000), ("餐飲", 1800), (DEFAULT_CATEGORY, 500), ("交通", 300)]
    assert await category_totals(db_session, year=2026) == expected
    assert await category_totals(db_session) == expected
    assert await category_totals(db_session, year=2025) == []


async def test_category_totals_by_month_buckets(db_session: AsyncSession) -> None:
    await _seed(db_session)

    assert await category_totals_by_month(db_session, [MONTH, PREVIOUS]) == {
        MONTH: {"餐飲": 1000, DEFAULT_CATEGORY: 500, "交通": 300},
        PREVIOUS: {"旅遊": 4000, "餐飲": 800},
    }


async def test_web_and_bot_report_the_same_month(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed(db_session)

    resp = await client.get(
        "/api/analytics/categories", params={"month": MONTH}, headers=auth_headers()
    )
    assert resp.status_code == 200
    web = [(item["category"], item["total"]) for item in resp.json()["data"]]
    bot = list(await fetch_category_summary(db_session, MONTH))

    assert web == bot == EXPECTED_MARCH


async def test_compare_includes_previous_only_category(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed(db_session)

    resp = await client.get(
        "/api/analytics/categories/compare",
        params={"month": MONTH},
        headers=auth_headers(),
    )
    assert resp.status_code == 200
    rows = {
        item["category"]: (item["total"], item["previous_total"])
        for item in resp.json()["data"]
    }
    assert rows == {
        "餐飲": (1000, 800),
        DEFAULT_CATEGORY: (500, None),
        "交通": (300, None),
        "旅遊": (0, 4000),
    }


async def test_payment_rows_are_excluded_from_category_sum_queries(
    db_session: AsyncSession,
) -> None:
    bill = Bill(
        bank_code="CATHAY",
        billing_month=MONTH,
        total_amount=130,
        due_date=date(2026, 4, 15),
    )
    db_session.add(bill)
    await db_session.flush()
    db_session.add_all(
        [
            Transaction(
                bill_id=bill.id,
                trans_date=date(2026, 3, 2),
                merchant="咖啡店",
                amount=100,
                category="餐飲",
            ),
            Transaction(
                bill_id=bill.id,
                trans_date=date(2026, 3, 3),
                merchant="咖啡店",
                amount=50,
                category="餐飲",
            ),
            Transaction(
                bill_id=bill.id,
                trans_date=date(2026, 3, 4),
                merchant="咖啡店退款",
                amount=-20,
                category="餐飲",
            ),
            Transaction(
                bill_id=bill.id,
                trans_date=date(2026, 3, 5),
                merchant="本行自動扣繳",
                amount=-30,
                kind=TransactionKind.PAYMENT,
                category="餐飲",
            ),
        ]
    )
    await db_session.commit()

    # Purchases and refund total 130; the payment would lower the raw sum to 100.
    assert await category_totals(db_session, month=MONTH) == [("餐飲", 130)]
    assert await category_totals_by_month(db_session, [MONTH]) == {MONTH: {"餐飲": 130}}
