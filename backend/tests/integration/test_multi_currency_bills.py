"""End-to-end integration tests for multi-currency statement balances (#245)."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ccas.bot.job import run_notify_job
from ccas.cli import (
    _render_bill_result_table,
    _render_bills_page_table,
    _render_payment_due_table,
)
from ccas.mcp.server import _execute_tool
from ccas.outbox import Outbox
from ccas.parser.banks.esun_v1 import EsunV1Parser
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.staging import write_parsed_statement
from ccas.scheduler.reminders import send_payment_reminders
from ccas.services.bills import get_bill, get_payment_due, list_bills
from ccas.services.payment_reminders import plan_due_reminders
from ccas.storage.models import BankConfig, Bill, StagedAttachment
from ccas.storage.write_transaction import write_transaction
from tests.integration.conftest import auth_headers


def _make_esun_multicurrency_pages() -> StatementPages:
    text = "\n".join(
        [
            "玉山 信用卡帳單",
            "這是您 114年11月 信用卡帳單",
            "2025/12/07 7.88%",
            "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
            "TWD 0 -63 -63 0",
            "USD 0.00 12.34 12.34 5.00",
            "JPY 0.00 6,000.00 6,000.00 3,500.00",
            "本期應繳總金額： TWD -63",
            "11/21 11/21 現金回饋折抵 TWD -63",
        ]
    )
    page = MagicMock(spec=StatementPage)
    page.text.return_value = text
    page.tables.return_value = []
    return StatementPages((page,), source_name="esun-mc.pdf")


async def _seed_multicurrency_and_twd_bills(
    session: AsyncSession,
) -> tuple[int, int]:
    session.add(
        BankConfig(
            bank_code="ESUN",
            bank_name="玉山銀行",
            gmail_filter="from:esun",
            active_parser_version="v1",
        )
    )
    att = StagedAttachment(
        bank_code="ESUN",
        gmail_message_id="msg-mc-e2e",
        gmail_attachment_id="att-mc-e2e",
        message_date=datetime(2025, 11, 25),
        original_filename="esun-mc.pdf",
        staged_path="/tmp/esun-mc.pdf",
        status="decrypted",
    )
    session.add(att)
    await session.commit()

    parsed = EsunV1Parser().parse(_make_esun_multicurrency_pages())
    async with write_transaction(session):
        await session.refresh(att)
        await write_parsed_statement(
            session,
            att,
            parsed,
            file_path="/tmp/esun-mc.pdf",
            force=False,
        )

    twd_bill = Bill(
        bank_code="ESUN",
        billing_month="2025-10",
        total_amount=500,
        due_date=date(2025, 11, 7),
        is_paid=True,
        is_notified=True,
    )
    session.add(twd_bill)
    await session.commit()

    mc_page = await list_bills(session, month="2025-11")
    mc_bill_id = mc_page.payload.data[0].id
    return mc_bill_id, twd_bill.id


async def test_usd_and_jpy_round_trip_across_rest_mcp_and_cli(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    mc_bill_id, twd_bill_id = await _seed_multicurrency_and_twd_bills(db_session)
    expected_foreign = [
        {"currency": "JPY", "total_amount": "6000.00", "min_payment": "3500.00"},
        {"currency": "USD", "total_amount": "12.34", "min_payment": "5.00"},
    ]

    # REST: GET /api/bills
    resp = await client.get("/api/bills", headers=auth_headers())
    assert resp.status_code == 200
    by_id = {item["id"]: item for item in resp.json()["data"]}
    assert by_id[mc_bill_id]["total_amount"] == -63
    assert by_id[mc_bill_id]["foreign_balances"] == expected_foreign
    assert by_id[twd_bill_id]["foreign_balances"] == []

    # REST: GET /api/bills/payment-due
    due_resp = await client.get("/api/bills/payment-due", headers=auth_headers())
    assert due_resp.status_code == 200
    due_items = due_resp.json()["data"]
    assert len(due_items) == 1
    assert due_items[0]["foreign_balances"] == expected_foreign

    # REST: PATCH /api/bills/{id}
    patch_resp = await client.patch(
        f"/api/bills/{mc_bill_id}",
        json={"is_paid": True},
        headers=auth_headers(),
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["data"]["foreign_balances"] == expected_foreign

    # Reset is_paid=False for payment-due MCP/CLI checks
    await client.patch(
        f"/api/bills/{mc_bill_id}",
        json={"is_paid": False},
        headers=auth_headers(),
    )

    # MCP tools: list_bills, get_bill, get_payment_due
    session_factory = async_sessionmaker(
        db_session.bind, class_=AsyncSession, expire_on_commit=False
    )
    with patch("ccas.mcp.server.get_session_factory", return_value=session_factory):
        mcp_list = await _execute_tool("list_bills", {"month": "2025-11"})
        mcp_get = await _execute_tool("get_bill", {"bill_id": mc_bill_id})
        mcp_due = await _execute_tool("get_payment_due", {})

    assert (
        mcp_list.payload.model_dump(mode="json")["data"][0]["foreign_balances"]
        == expected_foreign
    )
    assert (
        mcp_get.payload.model_dump(mode="json")["data"]["foreign_balances"]
        == expected_foreign
    )
    assert (
        mcp_due.payload.model_dump(mode="json")["data"][0]["foreign_balances"]
        == expected_foreign
    )

    # CLI JSON & table output
    bills_proj = await list_bills(db_session)
    bill_proj = await get_bill(db_session, mc_bill_id)
    due_proj = await get_payment_due(db_session)

    cli_json = json.loads(json.dumps(bill_proj.payload.model_dump(mode="json")))
    assert cli_json["data"]["foreign_balances"] == expected_foreign

    for rendered in (
        _render_bills_page_table(bills_proj.payload),
        _render_bill_result_table(bill_proj.payload),
        _render_payment_due_table(due_proj.payload),
    ):
        assert "Foreign Balances" in rendered
        assert "JPY 6000.00" in rendered
        assert "USD 12.34" in rendered


async def test_telegram_new_bill_notification_and_due_reminder_include_foreign_balances(
    db_session: AsyncSession,
) -> None:
    await _seed_multicurrency_and_twd_bills(db_session)

    sent_texts: list[str] = []

    async def _fake_transport(text: str) -> dict:
        sent_texts.append(text)
        return {"ok": True}

    outbox = Outbox(db_session, _fake_transport)

    notify_summary = await run_notify_job(db_session, outbox=outbox)
    assert notify_summary.sent_count == 1
    assert len(sent_texts) == 1
    assert "$-63 / JPY 6,000.00 / USD 12.34" in sent_texts[0]

    plan = await plan_due_reminders(db_session, today=date(2025, 12, 4))
    assert len(plan.reminders) == 1
    assert [
        (fb.currency, fb.total_amount) for fb in plan.reminders[0].foreign_balances
    ] == [
        ("JPY", Decimal("6000.00")),
        ("USD", Decimal("12.34")),
    ]

    sent_texts.clear()
    stats = await send_payment_reminders(
        db_session, today=date(2025, 12, 4), outbox=outbox
    )
    assert stats["sent"] == 1
    assert len(sent_texts) == 1
    assert "$-63 / JPY 6,000.00 / USD 12.34" in sent_texts[0]
