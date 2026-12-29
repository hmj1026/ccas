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
    contains_sensitive_data,
    sanitize_text,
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


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("卡號 4111111111111111", "卡號 [REDACTED_PAN]"),
        ("卡號4111111111111111", "卡號[REDACTED_PAN]"),
        ("卡號4111-1111-1111-1111", "卡號[REDACTED_PAN]"),
        ("4111111111111111元", "[REDACTED_PAN]元"),
        ("x password=abc", "x [REDACTED_CREDENTIAL]"),
        ("密碼password=abc", "密碼[REDACTED_CREDENTIAL]"),
        ("client_secret=abc", "client_[REDACTED_CREDENTIAL]"),
    ],
)
def test_values_next_to_other_text_are_detected_and_masked(
    raw: str, masked: str
) -> None:
    assert contains_sensitive_data(raw)
    assert sanitize_text(raw) == masked


@pytest.mark.parametrize(
    "text",
    [
        "訂單123456789012號",
        "金額1,234,567元",
        "繳款日2026-12-29前",
        "共12345678901234567890筆",
        # Letters and digits of one identifier, such as a run id from uuid4().hex.
        "60a6376bdcf44dd69905538382139910",
        "訂單AB4111111111111111",
    ],
)
def test_other_numbers_stay_readable(text: str) -> None:
    assert not contains_sensitive_data(text)
    assert sanitize_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "PAYMENT*12345678901234",
        "500便利商店 1234567890123456",
        "1234-5678-9012-3456",
    ],
)
def test_long_number_without_card_checksum_is_masked_but_not_blocked(
    text: str,
) -> None:
    assert not contains_sensitive_data(text)
    assert "[REDACTED_PAN]" in sanitize_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "500 4111111111111111",
        "4111111111111111 500",
        "12345 4111 1111 1111 1111",
        "2026-12-29 4111-1111-1111-1111 100",
        "4111 1111 1111 1111 5A",
        "5004111111111111111",
        "4111111111111111500",
        "５００４１１１１１１１１１１１１１１１",
        "卡號４１１１１１１１１１１１１１１１",
    ],
)
def test_card_number_among_other_digits_is_detected(text: str) -> None:
    assert contains_sensitive_data(text)


@pytest.mark.parametrize(
    "card",
    [
        pytest.param("4111111111111111", id="visa"),
        pytest.param("5111111111111118", id="mastercard"),
        pytest.param("2221111111111112", id="mastercard-2"),
        pytest.param("3528111111111110", id="jcb"),
        pytest.param("6211111111111115", id="unionpay"),
        pytest.param("6011111111111117", id="discover"),
        pytest.param("6511111111111112", id="discover-65"),
        pytest.param("341111111111111", id="amex"),
        pytest.param("36111111111111", id="diners"),
    ],
)
def test_card_number_joined_to_other_digits_is_detected(card: str) -> None:
    # Each issuer needs an extra digit that breaks the checksum of the whole number.
    joined = [card + digit for digit in "0123456789"]

    assert all(contains_sensitive_data(text) for text in joined)
