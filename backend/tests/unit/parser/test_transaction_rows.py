"""Unit tests for the shared bank transaction-row parser."""

from __future__ import annotations

import logging
import re
from datetime import date

from ccas.parser.banks.cathay_v1 import _ROW_LAYOUT as _CATHAY_ROW_LAYOUT
from ccas.parser.refund_utils import parse_amount_cell
from ccas.parser.transaction_rows import (
    RowLayout,
    TableRowColumns,
    extract_legacy_text_transactions,
    is_transaction_table,
    parse_simple_text_transaction,
    parse_table_row,
    parse_text_transaction,
)

from .conftest import make_mock_page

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
_CTBC_DATE_LAYOUT = RowLayout(
    header_requirements=(),
    row_shapes=(TableRowColumns(3, 0, 1, 2),),
    table_date_fallback=False,
)


def test_header_matches_any_declared_requirement_group() -> None:
    assert is_transaction_table([["日期", "交易日", "金額"], ["03/01"]], _LAYOUT)
    assert is_transaction_table([["入帳", "臺幣金額"]], _LAYOUT)
    assert not is_transaction_table([["交易日", "金額", "分期"]], _LAYOUT)
    assert not is_transaction_table([], _LAYOUT)


def test_parse_table_row_valid_shapes_dates_and_refunds() -> None:
    cases = [
        (
            "year-boundary",
            ["12/28", "12/30", "1234", "商店", "100"],
            2026,
            1,
            date(2025, 12, 28),
            date(2025, 12, 30),
            "商店",
            100,
        ),
        (
            "three-cell",
            ["03/01", "三欄商店", "100"],
            2026,
            3,
            date(2026, 3, 1),
            None,
            "三欄商店",
            100,
        ),
        (
            "western-full-date",
            ["2025/12/28", "商店", "100"],
            2026,
            3,
            date(2025, 12, 28),
            None,
            "商店",
            100,
        ),
        (
            "roc-full-date",
            ["115/03/05", "商店", "100"],
            2026,
            3,
            date(2026, 3, 5),
            None,
            "商店",
            100,
        ),
        (
            "refund-sign",
            ["03/01", "03/02", "1234", "退款－某商店", "120"],
            2026,
            3,
            date(2026, 3, 1),
            date(2026, 3, 2),
            "退款－某商店",
            -120,
        ),
    ]
    for (
        label,
        row,
        year,
        month,
        expected_trans,
        expected_posting,
        expected_merchant,
        expected_amount,
    ) in cases:
        item = parse_table_row(row, year, month, _LAYOUT, _LOGGER)
        assert item is not None, f"case {label!r}: expected parsed item"
        assert item.trans_date == expected_trans, f"case {label!r}: trans_date"
        assert item.posting_date == expected_posting, f"case {label!r}: posting_date"
        assert item.merchant == expected_merchant, f"case {label!r}: merchant"
        assert item.amount == expected_amount, f"case {label!r}: amount"


def test_parse_table_row_invalid_inputs_emit_warnings(caplog) -> None:
    cases = [
        ("too-few-cells", ["03/01", "商店"], _LAYOUT, "跳過欄位不足的交易行"),
        (
            "unparseable-amount",
            ["03/01", "商店", "not-an-amount"],
            _LAYOUT,
            "跳過無法解析的交易行",
        ),
        (
            "ctbc-no-full-date-fallback",
            ["115/03/05", "商店", "100"],
            _CTBC_DATE_LAYOUT,
            "跳過無法解析交易日的行",
        ),
        (
            "unparseable-date",
            ["not-date", "03/02", "1234", "商店", "120"],
            _LAYOUT,
            "跳過無法解析交易日的行",
        ),
    ]
    for label, row, layout, expected_warning in cases:
        caplog.clear()
        cells: list[str | None] = list(row)
        with caplog.at_level(logging.WARNING, logger=_LOGGER.name):
            item = parse_table_row(cells, 2026, 3, layout, _LOGGER)

        assert item is None, f"case {label!r}: expected None"
        assert expected_warning in caplog.text, f"case {label!r}: missing warning"


def test_text_transaction_parsers_apply_refund_sign_rule() -> None:
    full_pattern = _LAYOUT.full_text_pattern
    assert full_pattern is not None
    full_match = full_pattern.fullmatch("2026/03/01 2026/03/02 退款－某商店 120")
    assert full_match is not None
    full_item = parse_text_transaction(full_match, 2026, 3, _LAYOUT, _LOGGER)
    assert full_item is not None
    assert full_item.amount == -120

    simple_pattern = _LAYOUT.simple_text_pattern
    assert simple_pattern is not None
    simple_match = simple_pattern.fullmatch("2026/03/01 退款－某商店 120")
    assert simple_match is not None
    simple_item = parse_simple_text_transaction(simple_match, 2026, 3, _LAYOUT, _LOGGER)
    assert simple_item is not None
    assert simple_item.trans_date == date(2026, 3, 1)
    assert simple_item.merchant == "退款－某商店"
    assert simple_item.amount == -120


def test_legacy_text_parser_falls_back_to_simple_pattern_and_transforms_text() -> None:
    raw_text = "ROW=03/01 Simple Store 100"
    transformed_texts: list[str] = []

    def text_transform(text: str) -> str:
        transformed_texts.append(text)
        return text.replace("ROW=", "2026/")

    items = extract_legacy_text_transactions(
        [make_mock_page(raw_text)],
        2026,
        3,
        _LAYOUT,
        _LOGGER,
        text_transform=text_transform,
    )

    assert len(items) == 1
    assert items[0].trans_date == date(2026, 3, 1)
    assert items[0].merchant == "Simple Store"
    assert items[0].amount == 100
    assert transformed_texts == [raw_text, raw_text]


def test_cathay_special_row_hook_valid_and_invalid_dates(caplog) -> None:
    valid_row: list[str | None] = [
        "03/01",
        "03/05",
        "商店",
        "100",
        "1234",
        "1234",
        "x",
        "y",
    ]
    item = parse_table_row(valid_row, 2026, 3, _CATHAY_ROW_LAYOUT, _LOGGER)
    assert item is not None
    assert item.trans_date == date(2026, 3, 1)
    assert item.posting_date == date(2026, 3, 5)
    assert item.merchant == "商店"
    assert item.amount == 100
    assert item.card_last4 == "1234"

    invalid_row: list[str | None] = [
        "02/30",
        "02/30",
        "商店",
        "100",
        "1234",
        "1234",
        "x",
        "y",
    ]
    with caplog.at_level(logging.WARNING, logger=_LOGGER.name):
        skipped = parse_table_row(invalid_row, 2026, 3, _CATHAY_ROW_LAYOUT, _LOGGER)
    assert skipped is None
    assert "跳過無法解析的交易行" in caplog.text
