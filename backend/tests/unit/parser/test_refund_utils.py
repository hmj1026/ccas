"""Tests for the shared refund / credit detection helpers."""

from __future__ import annotations

import pytest

from ccas.parser.refund_utils import (
    is_refund_merchant,
    parse_amount_cell,
    parse_optional_amount,
)


def test_is_refund_merchant() -> None:
    for merchant in (
        "退款－某商家",
        "退費",
        "沖銷利息",
        "取消授權 某筆",
        "  退款 某商家",
    ):
        assert is_refund_merchant(merchant), f"expected refund: {merchant!r}"

    # 「退」在商家中段不算（避免誤殺「退休俱樂部」等合法商家）。
    for merchant in ("退休俱樂部", "星巴克", "", "   ", "永豐自扣已入帳"):
        assert not is_refund_merchant(merchant), f"expected non-refund: {merchant!r}"

    assert is_refund_merchant("永豐自扣已入帳", extra_keywords=("永豐自扣",))


def test_parse_amount_cell() -> None:
    cases = (
        ("500", 500),
        ("1,450", 1450),
        ("  500  ", 500),
        ("-500", -500),
        ("－7,147", -7147),
        ("(500)", -500),
        ("（1,200）", -1200),
    )
    for raw, expected in cases:
        assert parse_amount_cell(raw) == expected, f"raw={raw!r}"

    for invalid in ("not-a-number", ""):
        with pytest.raises(ValueError):
            parse_amount_cell(invalid)


def test_parse_optional_amount() -> None:
    cases: tuple[tuple[str, int | None], ...] = (
        ("1,234", 1234),
        ("-1,234", -1234),
        ("(1,234)", -1234),
        (",", None),
        ("1,23", None),
        ("", None),
        ("not an amount", None),
    )
    for raw, expected in cases:
        assert parse_optional_amount(raw) == expected, f"raw={raw!r}"
