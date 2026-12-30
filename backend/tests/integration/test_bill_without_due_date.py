"""A bill without a due date (bank printed 無需繳款) is settled everywhere.

The bill is written through the parser's staging path, as the pipeline does,
and then read back through every surface that lists bills or reminds.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.bot.formatting import format_status
from ccas.bot.queries import fetch_bills_by_month, fetch_upcoming_bills
from ccas.messaging import render_new_bill_notification
from ccas.parser.result import ParseResult, TransactionItem
from ccas.parser.staging import write_parsed_statement
from ccas.services.bills import get_payment_due, list_bills
from ccas.services.payment_reminders import active_banners, plan_due_reminders
from ccas.storage.models import Bill, StagedAttachment
from ccas.storage.write_transaction import write_transaction
from tests.integration.conftest import auth_headers

_BILLING_MONTH = "2026-02"


async def _seed_bill_without_due_date(session: AsyncSession) -> Bill:
    attachment = StagedAttachment(
        bank_code="UBOT",
        gmail_message_id="msg-ubot",
        gmail_attachment_id="att-ubot",
        message_date=datetime(2026, 2, 25),
        original_filename="ubot.pdf",
        status="decrypted",
    )
    session.add(attachment)
    await session.commit()
    async with write_transaction(session):
        await session.refresh(attachment)
        await write_parsed_statement(
            session,
            attachment,
            ParseResult(
                bank_code="UBOT",
                billing_month=_BILLING_MONTH,
                total_amount=0,
                due_date=None,
                no_payment_due=True,
                transactions=(
                    TransactionItem(
                        trans_date=date(2026, 2, 3), merchant="測試商店", amount=500
                    ),
                ),
            ),
            file_path=None,
            force=False,
        )
    return (
        await session.scalars(
            select(Bill).where(
                Bill.bank_code == "UBOT", Bill.billing_month == _BILLING_MONTH
            )
        )
    ).one()


async def test_bills_api_lists_it_paid_with_null_due_date(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    bill = await _seed_bill_without_due_date(db_session)

    bills = await client.get(
        f"/api/bills?month={_BILLING_MONTH}", headers=auth_headers()
    )
    transactions = await client.get(
        f"/api/bills/{bill.id}/transactions", headers=auth_headers()
    )

    assert bills.status_code == 200
    [item] = bills.json()["data"]
    assert item["due_date"] is None
    assert item["is_paid"] is True
    assert transactions.status_code == 200
    assert [t["merchant"] for t in transactions.json()["data"]] == ["測試商店"]


async def test_bills_api_lists_it_under_paid_not_unpaid(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_bill_without_due_date(db_session)

    unpaid = await client.get("/api/bills?status=unpaid", headers=auth_headers())
    paid = await client.get("/api/bills?status=paid", headers=auth_headers())

    assert unpaid.json()["data"] == []
    assert len(paid.json()["data"]) == 1


async def test_it_cannot_be_marked_unpaid(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    bill = await _seed_bill_without_due_date(db_session)

    response = await client.patch(
        f"/api/bills/{bill.id}", json={"is_paid": False}, headers=auth_headers()
    )

    assert response.status_code == 409
    await db_session.refresh(bill)
    assert bill.is_paid is True


async def test_it_is_absent_from_the_payment_due_list(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_bill_without_due_date(db_session)

    response = await client.get("/api/bills/payment-due", headers=auth_headers())
    projection = await get_payment_due(db_session)

    assert response.status_code == 200
    assert response.json()["data"] == []
    assert projection.payload.data == []


async def test_agent_bill_has_null_due_date_and_a_stable_key(
    db_session: AsyncSession,
) -> None:
    await _seed_bill_without_due_date(db_session)

    projection = await list_bills(db_session, month=_BILLING_MONTH)

    [agent_bill] = projection.payload.data
    assert agent_bill.due_date is None
    assert agent_bill.is_paid is True
    assert agent_bill.reconciliation_key == f"UBOT:{_BILLING_MONTH}:no-due"


async def test_overview_and_reminder_settings_leave_it_out(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _seed_bill_without_due_date(db_session)

    overview = await client.get(
        f"/api/overview?month={_BILLING_MONTH}", headers=auth_headers()
    )
    settings = await client.get("/api/reminders/settings", headers=auth_headers())

    assert overview.status_code == 200
    assert overview.json()["data"]["upcoming_bills"] == []
    assert overview.json()["data"]["reminder_banners"] == []
    assert overview.json()["data"]["total_unpaid"] == 0
    assert settings.status_code == 200
    assert settings.json()["data"] == []


async def test_reminder_endpoints_refuse_it(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    bill_id = (await _seed_bill_without_due_date(db_session)).id

    update = await client.put(
        f"/api/reminders/{bill_id}/settings",
        json={"enabled": True},
        headers=auth_headers(),
    )
    push = await client.post(f"/api/reminders/{bill_id}/test", headers=auth_headers())

    assert update.status_code == 409
    assert push.status_code == 409
    assert await active_banners(db_session) == []


async def test_reminder_schedule_and_bot_never_list_it(
    db_session: AsyncSession,
) -> None:
    await _seed_bill_without_due_date(db_session)
    today = date(2026, 2, 10)

    plans = [
        await plan_due_reminders(db_session, today + timedelta(days=offset))
        for offset in range(-40, 40)
    ]
    upcoming = await fetch_upcoming_bills(db_session, today=today, days=60)
    unpaid = await fetch_bills_by_month(
        db_session, _BILLING_MONTH, paid_filter="unpaid"
    )

    assert all(plan.reminders == [] and plan.disabled_bill_ids == [] for plan in plans)
    assert upcoming == []
    assert unpaid == []


async def test_bot_and_new_bill_notice_show_no_payment_due(
    db_session: AsyncSession,
) -> None:
    await _seed_bill_without_due_date(db_session)

    bills = await fetch_bills_by_month(db_session, _BILLING_MONTH)
    listing = format_status(bills, {"UBOT": "聯邦銀行"}, filter_label="全部")
    notice = render_new_bill_notification("聯邦銀行", _BILLING_MONTH, 0, None)

    assert "無需繳款" in listing
    assert "None" not in listing
    assert "到期日：無需繳款" in notice
