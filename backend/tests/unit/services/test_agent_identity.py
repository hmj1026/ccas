"""Contract tests for Agent reconciliation identity and sensitive data handling."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

import pytest

from ccas.services.identity import (
    build_bill_reconciliation_key,
    build_transaction_reconciliation_key,
    canonical_quote,
)
from ccas.services.query_errors import AgentQueryError


async def test_canonical_quote_and_bill_identity() -> None:
    assert canonical_quote("台北: A/B#") == "%E5%8F%B0%E5%8C%97%3A%20A%2FB%23"

    for cards, expected in (
        (["5678", "1234", "1234"], "CTBC:2026-03:1234,5678"),
        ([], "CTBC:2026-03:due-2026-04-15"),
    ):
        actual = build_bill_reconciliation_key(
            bank_code="CTBC",
            billing_month="2026-03",
            card_last4s=cards,
            due_date=date(2026, 4, 15),
        )
        assert actual == expected, f"cards={cards!r}"


async def test_transaction_identity_negative_amount_and_dup_ordinal() -> None:
    cases = (
        (-250, "Cafe:台北", 1, "42:2026-03-14:-250:Cafe%3A%E5%8F%B0%E5%8C%97"),
        (-250, "Cafe:台北", 2, "42:2026-03-14:-250:Cafe%3A%E5%8F%B0%E5%8C%97#2"),
    )
    for amount, merchant, dup_ordinal, expected in cases:
        actual = build_transaction_reconciliation_key(
            bill_id=42,
            trans_date=date(2026, 3, 14),
            amount=amount,
            merchant=merchant,
            dup_ordinal=dup_ordinal,
        )
        assert actual == expected, f"dup_ordinal={dup_ordinal}"


async def test_sensitive_identity_component_fails_safe() -> None:
    cases: tuple[tuple[Callable[..., str], dict[str, Any], str], ...] = (
        (
            build_bill_reconciliation_key,
            {
                "bank_code": "CTBC password=card-secret",
                "billing_month": "2026-03",
                "card_last4s": [],
                "due_date": date(2026, 4, 15),
            },
            "card-secret",
        ),
        (
            build_bill_reconciliation_key,
            {
                "bank_code": "CTBC 4111111111111111",
                "billing_month": "2026-03",
                "card_last4s": [],
                "due_date": date(2026, 4, 15),
            },
            "4111111111111111",
        ),
        (
            build_transaction_reconciliation_key,
            {
                "bill_id": 42,
                "trans_date": date(2026, 3, 14),
                "amount": -250,
                "merchant": "Cafe token=merchant-secret",
            },
            "merchant-secret",
        ),
        (
            build_transaction_reconciliation_key,
            {
                "bill_id": 42,
                "trans_date": date(2026, 3, 14),
                "amount": -250,
                "merchant": "Cafe 4111111111111111",
            },
            "4111111111111111",
        ),
    )
    for builder, kwargs, secret in cases:
        with pytest.raises(AgentQueryError) as caught:
            builder(**kwargs)
        error = caught.value
        assert error.code == "needs_human", f"secret={secret!r}"
        assert error.needs_human is True, f"secret={secret!r}"
        assert secret not in error.message, f"leaked secret={secret!r}"
