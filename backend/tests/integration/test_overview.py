"""Overview API 測試。"""

from datetime import UTC, date, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.storage.models import Bill, ReminderBanner
from tests.integration.conftest import auth_headers, make_ctbc_bank_config


async def _seed_data(session: AsyncSession, month: str = "2026-03"):
    """建立測試資料。"""
    bank = make_ctbc_bank_config()
    session.add(bank)

    bill1 = Bill(
        bank_code="CTBC",
        billing_month=month,
        total_amount=10000,
        due_date=date.today() + timedelta(days=3),
        is_paid=False,
    )
    bill2 = Bill(
        bank_code="ESUN",
        billing_month=month,
        total_amount=5000,
        due_date=date.today() + timedelta(days=30),
        is_paid=True,
    )
    session.add_all([bill1, bill2])
    await session.commit()


async def test_overview_default_month(client: AsyncClient, db_session: AsyncSession):
    """未指定月份時回傳最近有資料月份的摘要。"""
    current_month = date.today().strftime("%Y-%m")
    await _seed_data(db_session, current_month)

    response = await client.get("/api/overview", headers=auth_headers())
    assert response.status_code == 200

    data = response.json()["data"]
    assert data["month"] == current_month
    assert data["total_spending"] == 15000
    assert data["total_paid"] == 5000
    assert data["total_unpaid"] == 10000


async def test_overview_default_resolves_to_latest_data_month(
    client: AsyncClient, db_session: AsyncSession
):
    """未指定月份且資料不在當月時，自動解析為最近有帳單的月份。"""
    await _seed_data(db_session, "2024-06")

    response = await client.get("/api/overview", headers=auth_headers())
    assert response.status_code == 200
    assert response.json()["data"]["month"] == "2024-06"
    assert response.json()["data"]["total_spending"] == 15000


async def test_overview_empty_db_falls_back_to_current_month(
    client: AsyncClient, db_session: AsyncSession
):
    """DB 無帳單時，預設月份 fallback 為當月（結果為零）。"""
    response = await client.get("/api/overview", headers=auth_headers())
    assert response.status_code == 200

    data = response.json()["data"]
    assert data["month"] == date.today().strftime("%Y-%m")
    assert data["total_spending"] == 0


async def test_overview_specified_month(client: AsyncClient, db_session: AsyncSession):
    """指定月份時回傳該月份摘要。"""
    await _seed_data(db_session, "2026-01")

    response = await client.get("/api/overview?month=2026-01", headers=auth_headers())
    assert response.status_code == 200
    assert response.json()["data"]["month"] == "2026-01"
    assert response.json()["data"]["total_spending"] == 15000


async def test_overview_upcoming_bills(client: AsyncClient, db_session: AsyncSession):
    """摘要包含即將到期的未繳帳單。"""
    current_month = date.today().strftime("%Y-%m")
    await _seed_data(db_session, current_month)

    response = await client.get("/api/overview", headers=auth_headers())
    data = response.json()["data"]
    upcoming = data["upcoming_bills"]
    # bill1 到期日在 3 天後且未繳，應該出現
    assert len(upcoming) >= 1
    assert upcoming[0]["bank_code"] == "CTBC"
    assert upcoming[0]["is_paid"] is False


async def test_overview_requires_auth(client: AsyncClient):
    """R31：缺 Token 的 overview 請求回 401。"""
    response = await client.get("/api/overview")
    assert response.status_code == 401


async def test_overview_rejects_bad_month_pattern(client: AsyncClient):
    """R31：month 不符 YYYY-MM 樣式回 422。"""
    response = await client.get("/api/overview?month=2026-13", headers=auth_headers())
    assert response.status_code == 422


async def test_overview_reminder_banners_only_active_unpaid(
    client: AsyncClient, db_session: AsyncSession
):
    """reminder_banners 只回未過期且帳單未繳的付款提醒橫幅。"""
    await _seed_data(db_session, "2026-03")
    unpaid = (
        await db_session.execute(select(Bill).where(Bill.is_paid.is_(False)))
    ).scalar_one()
    paid = (
        await db_session.execute(select(Bill).where(Bill.is_paid.is_(True)))
    ).scalar_one()
    now = datetime.now(UTC)
    db_session.add_all(
        [
            ReminderBanner(
                bill_id=unpaid.id, kind="3day", expires_at=now + timedelta(hours=5)
            ),
            ReminderBanner(
                bill_id=unpaid.id, kind="test", expires_at=now + timedelta(minutes=5)
            ),
            ReminderBanner(
                bill_id=unpaid.id, kind="1day", expires_at=now - timedelta(minutes=1)
            ),
            ReminderBanner(
                bill_id=paid.id, kind="3day", expires_at=now + timedelta(hours=5)
            ),
        ]
    )
    await db_session.commit()

    response = await client.get("/api/overview", headers=auth_headers())
    assert response.status_code == 200
    banners = response.json()["data"]["reminder_banners"]
    assert [(b["bill_id"], b["kind"], b["is_test"]) for b in banners] == [
        (unpaid.id, "3day", False),
        (unpaid.id, "test", True),
    ]
    assert banners[0]["bank_name"] == "中國信託"
    assert banners[0]["total_amount"] == 10000
    assert banners[0]["days_before"] == 3
    assert banners[1]["days_before"] is None
