"""Shared Agent bill projections retain optional parser metadata."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.services import bills as bill_service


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
