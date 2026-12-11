"""Unit tests for the shared bank transaction-row parser."""

from __future__ import annotations

import logging
import re
from datetime import date

import pytest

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


def test_three_cell_table_row_shape_is_supported() -> None:
    item = parse_table_row(["03/01", "三欄商店", "100"], 2026, 3, _LAYOUT, _LOGGER)

    assert item is not None
    assert item.trans_date == date(2026, 3, 1)
    assert item.merchant == "三欄商店"
    assert item.amount == 100


def test_too_few_table_cells_emit_warning(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=_LOGGER.name):
        item = parse_table_row(["03/01", "商店"], 2026, 3, _LAYOUT, _LOGGER)

    assert item is None
    assert "跳過欄位不足的交易行" in caplog.text


def test_unparseable_table_amount_emits_warning(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=_LOGGER.name):
        item = parse_table_row(
            ["03/01", "商店", "not-an-amount"], 2026, 3, _LAYOUT, _LOGGER
        )

    assert item is None
    assert "跳過無法解析的交易行" in caplog.text


@pytest.mark.parametrize(
    ("raw_date", "expected_date"),
    [
        ("2025/12/28", date(2025, 12, 28)),
        ("115/03/05", date(2026, 3, 5)),
    ],
)
def test_table_full_date_fallback_accepts_western_and_roc_dates(
    raw_date: str, expected_date: date
) -> None:
    item = parse_table_row([raw_date, "商店", "100"], 2026, 3, _LAYOUT, _LOGGER)

    assert item is not None
    assert item.trans_date == expected_date


def test_ctbc_layout_does_not_fallback_to_full_table_dates(caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=_LOGGER.name):
        item = parse_table_row(
            ["115/03/05", "商店", "100"], 2026, 3, _CTBC_DATE_LAYOUT, _LOGGER
        )

    assert item is None
    assert "跳過無法解析交易日的行" in caplog.text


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


def test_simple_text_transaction_is_parsed_and_refund_is_negative() -> None:
    pattern = _LAYOUT.simple_text_pattern
    assert pattern is not None
    match = pattern.fullmatch("2026/03/01 退款－某商店 120")
    assert match is not None

    item = parse_simple_text_transaction(match, 2026, 3, _LAYOUT, _LOGGER)

    assert item is not None
    assert item.trans_date == date(2026, 3, 1)
    assert item.merchant == "退款－某商店"
    assert item.amount == -120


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


def test_cathay_special_row_hook_parses_supported_shape() -> None:
    row: list[str | None] = [
        "03/01",
        "03/05",
        "商店",
        "100",
        "1234",
        "1234",
        "x",
        "y",
    ]

    item = parse_table_row(row, 2026, 3, _CATHAY_ROW_LAYOUT, _LOGGER)

    assert item is not None
    assert item.trans_date == date(2026, 3, 1)
    assert item.posting_date == date(2026, 3, 5)
    assert item.merchant == "商店"
    assert item.amount == 100
    assert item.card_last4 == "1234"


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


def test_special_row_with_invalid_date_is_skipped_with_shared_warning(caplog) -> None:
    row: list[str | None] = [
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
        item = parse_table_row(row, 2026, 3, _CATHAY_ROW_LAYOUT, _LOGGER)

    assert item is None
    assert "跳過無法解析的交易行" in caplog.text
