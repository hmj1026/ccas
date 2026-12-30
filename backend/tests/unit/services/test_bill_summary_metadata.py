"""Shared Agent bill projections retain optional parser metadata."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.api.deps import PaginationParams
from ccas.api.routers.bills import list_bills as rest_list_bills
from ccas.parser.result import ParseResult
from ccas.parser.staging import write_parsed_statement
from ccas.services import bills as bill_service
from ccas.storage.models import BankConfig, Base, Bill, StagedAttachment
from ccas.storage.write_transaction import write_transaction


@pytest.mark.parametrize(
    ("min_payment", "closing_date"),
    [(None, None), (1250, date(2026, 3, 25))],
)
async def test_list_bill_and_payment_due_projections_include_metadata(
    monkeypatch: pytest.MonkeyPatch,
    min_payment: int | None,
    closing_date: date | None,
) -> None:
    bill = SimpleNamespace(
        id=1,
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=12345,
        due_date=date(2026, 4, 15),
        is_paid=False,
        file_path=None,
        created_at=datetime(2026, 4, 1),
        min_payment=min_payment,
        closing_date=closing_date,
    )
    monkeypatch.setattr(
        bill_service,
        "fetch_bank_names",
        AsyncMock(return_value={"CTBC": "中國信託"}),
    )
    monkeypatch.setattr(
        bill_service,
        "list_bills_query",
        AsyncMock(return_value=([bill], 1, 1, False)),
    )
    monkeypatch.setattr(
        bill_service,
        "get_bill_by_id",
        AsyncMock(return_value=bill),
    )
    monkeypatch.setattr(
        bill_service,
        "get_payment_due_query",
        AsyncMock(return_value=[bill]),
    )
    monkeypatch.setattr(
        bill_service,
        "fetch_card_last4s_for_bills",
        AsyncMock(return_value={1: []}),
    )
    session = cast(AsyncSession, object())

    listed = await bill_service.list_bills(session)
    detailed = await bill_service.get_bill(session, bill_id=1)
    payment_due = await bill_service.get_payment_due(session)

    agent_bills: tuple[Any, ...] = (
        listed.payload.data[0],
        detailed.payload.data,
        payment_due.payload.data[0],
    )
    for agent_bill in agent_bills:
        assert agent_bill.min_payment == min_payment
        assert agent_bill.closing_date == closing_date
        serialized = agent_bill.model_dump(mode="json")
        assert serialized["min_payment"] == min_payment
        assert serialized["closing_date"] == (
            closing_date.isoformat() if closing_date is not None else None
        )


async def test_database_bill_metadata_reaches_rest_and_all_agent_bill_reads() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(
            engine, class_=AsyncSession, expire_on_commit=False
        )
        async with session_factory() as session:
            session.add(
                BankConfig(
                    bank_code="CTBC",
                    bank_name="中國信託",
                    gmail_filter="",
                )
            )
            attachment = StagedAttachment(
                bank_code="CTBC",
                gmail_message_id="metadata-e2e-message",
                gmail_attachment_id="metadata-e2e-attachment",
                message_date=datetime(2026, 3, 10),
                original_filename="statement.pdf",
                staged_path="/tmp/CTBC/statement.pdf",
                status="decrypted",
            )
            session.add(attachment)
            await session.commit()

            async with write_transaction(session):
                await session.refresh(attachment)
                outcome = await write_parsed_statement(
                    session,
                    attachment,
                    ParseResult(
                        bank_code="CTBC",
                        billing_month="2026-03",
                        total_amount=12345,
                        due_date=date(2026, 4, 15),
                        transactions=(),
                        min_payment=1250,
                        closing_date=date(2026, 3, 25),
                    ),
                    file_path=None,
                    force=False,
                )
            assert outcome.value == "created"
            stored = await session.scalar(
                select(Bill).where(
                    Bill.bank_code == "CTBC", Bill.billing_month == "2026-03"
                )
            )
            assert stored is not None
            bill_id = stored.id

            rest_response = await rest_list_bills(
                month="2026-03",
                year=None,
                bank_code="CTBC",
                status="all",
                pagination=PaginationParams(page=1, page_size=20),
                session=session,
            )
            list_response = await bill_service.list_bills(session, month="2026-03")
            detail_response = await bill_service.get_bill(session, bill_id=bill_id)
            due_response = await bill_service.get_payment_due(session)

            rest_bill = rest_response.data[0]
            agent_bills = (
                list_response.payload.data[0],
                detail_response.payload.data,
                due_response.payload.data[0],
            )
            assert (rest_bill.min_payment, rest_bill.closing_date) == (
                1250,
                date(2026, 3, 25),
            )
            for agent_bill in agent_bills:
                assert (agent_bill.min_payment, agent_bill.closing_date) == (
                    1250,
                    date(2026, 3, 25),
                )
    finally:
        await engine.dispose()
