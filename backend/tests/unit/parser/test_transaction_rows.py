"""Unit tests for the shared bank transaction-row parser."""

from __future__ import annotations

import logging
import re
from datetime import date

from ccas.parser.refund_utils import parse_amount_cell
from ccas.parser.transaction_rows import (
    RowLayout,
    TableRowColumns,
    is_transaction_table,
    parse_table_row,
    parse_text_transaction,
)

_LOGGER = logging.getLogger("ccas.parser.transaction_rows")
_LAYOUT = RowLayout(
    header_requirements=(("交易日", "金額"), ("入帳", "臺幣金額")),
    excluded_header_tokens=("分期",),
    row_shapes=(
        TableRowColumns(5, 0, 3, 4, posting_date=1, card_last4=2),
        TableRowColumns(3, 0, 1, 2),
    ),
    amount_parser=parse_amount_cell,
    full_text_pattern=re.compile(
        r"(\d{4}/\d{2}/\d{2}) (\d{4}/\d{2}/\d{2}) (.+) ([\d,]+)"
    ),
    simple_text_pattern=re.compile(r"(\d{4}/\d{2}/\d{2}) (.+) ([\d,]+)"),
)


def test_header_matches_any_declared_requirement_group() -> None:
    assert is_transaction_table([["日期", "交易日", "金額"], ["03/01"]], _LAYOUT)
    assert is_transaction_table([["入帳", "臺幣金額"]], _LAYOUT)
    assert not is_transaction_table([["交易日", "金額", "分期"]], _LAYOUT)
    assert not is_transaction_table([], _LAYOUT)


def test_table_dates_are_completed_across_billing_year_boundary() -> None:
    item = parse_table_row(
        ["12/28", "12/30", "1234", "商店", "100"],
        2026,
        1,
        _LAYOUT,
        _LOGGER,
    )
    assert item is not None
    assert item.trans_date == date(2025, 12, 28)
    assert item.posting_date == date(2025, 12, 30)


def test_refund_merchant_forces_a_negative_amount() -> None:
    item = parse_table_row(
        ["03/01", "03/02", "1234", "退款－某商店", "120"],
        2026,
        3,
        _LAYOUT,
        _LOGGER,
    )
    assert item is not None
    assert item.amount == -120


def test_standard_text_row_uses_shared_refund_sign_rule() -> None:
    pattern = _LAYOUT.full_text_pattern
    assert pattern is not None
    match = pattern.fullmatch("2026/03/01 2026/03/02 退款－某商店 120")
    assert match is not None
    item = parse_text_transaction(match, 2026, 3, _LAYOUT, _LOGGER)
    assert item is not None
    assert item.amount == -120


def test_unparseable_table_date_emits_shared_warning(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=_LOGGER.name):
        item = parse_table_row(
            ["not-date", "03/02", "1234", "商店", "120"],
            2026,
            3,
            _LAYOUT,
            _LOGGER,
        )
    assert item is None
    assert "跳過無法解析交易日的行" in caplog.text
