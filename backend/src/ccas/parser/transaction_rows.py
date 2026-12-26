"""Shared parsing skeleton for bank transaction rows.

Bank parsers provide the small set of layout-specific choices in ``RowLayout``;
this module owns header matching, date completion, amount parsing, refund signs,
row warnings, and the standard full/simple text fallbacks.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from re import Pattern

from ccas.parser.dates import parse_mmdd, parse_slash_date
from ccas.parser.pages import StatementPage
from ccas.parser.refund_utils import is_refund_merchant, parse_amount_cell
from ccas.parser.result import TransactionItem
from ccas.shared.merchants import (
    UNREADABLE_MERCHANT_PLACEHOLDER as UNREADABLE_MERCHANT_PLACEHOLDER,
)

AmountParser = Callable[[str], int]
RefundPredicate = Callable[[str, str, int], bool]
MerchantTransform = Callable[[str], str]
SpecialRowMatcher = Callable[[list[str]], bool]
SpecialRowParser = Callable[[list[str], int, int], TransactionItem | None]


def _parse_refund_merchant(_raw_line: str, merchant: str, _amount: int) -> bool:
    return is_refund_merchant(merchant)


def _identity(merchant: str) -> str:
    return merchant


def parse_integer_amount(raw: str) -> int:
    """Parse the bank rows that encode integer amounts with comma separators."""
    return int(raw.replace(",", ""))


@dataclass(frozen=True)
class TableRowColumns:
    """Cell positions for one supported table row shape."""

    minimum_cells: int
    transaction_date: int
    merchant: int
    amount: int
    posting_date: int | None = None
    card_last4: int | None = None


@dataclass(frozen=True)
class RowLayout:
    """Bank-specific transaction row choices consumed by the shared skeleton."""

    header_requirements: tuple[tuple[str, ...], ...]
    row_shapes: tuple[TableRowColumns, ...]
    amount_parser: AmountParser = parse_amount_cell
    excluded_header_tokens: tuple[str, ...] = ()
    table_date_fallback: bool = True
    merchant_transform: MerchantTransform = _identity
    refund_predicate: RefundPredicate = _parse_refund_merchant
    table_refund_uses_amount_text: bool = False
    full_text_pattern: Pattern[str] | None = None
    simple_text_pattern: Pattern[str] | None = None
    table_date_warning: str = "跳過無法解析交易日的行: %s"
    table_short_warning: str = "跳過欄位不足的交易行: %s"
    table_unparseable_warning: str = "跳過無法解析的交易行: %s"
    text_unparseable_warning: str = "跳過無法解析的交易行: %s"
    special_row_matcher: SpecialRowMatcher | None = None
    special_row_parser: SpecialRowParser | None = None


def is_transaction_table(table: list[list[str | None]], layout: RowLayout) -> bool:
    """Return whether a table header satisfies this bank's keyword groups."""
    if not table:
        return False
    header_text = " ".join(str(cell or "") for cell in table[0])
    if any(token in header_text for token in layout.excluded_header_tokens):
        return False
    return any(
        all(keyword in header_text for keyword in requirements)
        for requirements in layout.header_requirements
    )


def _parse_table_date(
    raw: str, billing_year: int, billing_month_num: int, layout: RowLayout
) -> date | None:
    parsed = parse_mmdd(raw, billing_year, billing_month_num)
    if parsed is None and layout.table_date_fallback:
        parsed = parse_slash_date(raw, billing_year, billing_month_num)
    return parsed


def parse_table_row(
    row: list[str | None],
    billing_year: int,
    billing_month_num: int,
    layout: RowLayout,
    logger: logging.Logger,
) -> TransactionItem | None:
    """Parse a table row using its configured shapes and shared conventions."""
    cells = [str(cell or "").strip() for cell in row]
    try:
        if layout.special_row_matcher and layout.special_row_parser:
            if layout.special_row_matcher(cells):
                return layout.special_row_parser(cells, billing_year, billing_month_num)

        for shape in layout.row_shapes:
            if len(cells) < shape.minimum_cells:
                continue
            raw_trans_date = cells[shape.transaction_date]
            trans_date = _parse_table_date(
                raw_trans_date, billing_year, billing_month_num, layout
            )
            if trans_date is None:
                logger.warning(layout.table_date_warning, cells)
                return None

            raw_merchant = cells[shape.merchant]
            merchant = layout.merchant_transform(raw_merchant)
            raw_amount = cells[shape.amount]
            amount = layout.amount_parser(raw_amount)
            refund_source = raw_amount if layout.table_refund_uses_amount_text else ""
            if layout.refund_predicate(refund_source, merchant, amount):
                amount = -abs(amount)

            posting_date = None
            if shape.posting_date is not None:
                posting_date = _parse_table_date(
                    cells[shape.posting_date], billing_year, billing_month_num, layout
                )

            card_last4 = None
            if shape.card_last4 is not None:
                raw_card_last4 = cells[shape.card_last4]
                if raw_card_last4.isdigit() and len(raw_card_last4) == 4:
                    card_last4 = raw_card_last4

            return TransactionItem(
                trans_date=trans_date,
                merchant=merchant,
                amount=amount,
                posting_date=posting_date,
                card_last4=card_last4,
            )
    except (ValueError, IndexError):
        logger.warning(layout.table_unparseable_warning, row)
        return None

    logger.warning(layout.table_short_warning, cells)
    return None


def extract_transactions_table(
    pages: Sequence[StatementPage],
    billing_year: int,
    billing_month_num: int,
    layout: RowLayout,
    logger: logging.Logger,
) -> list[TransactionItem]:
    """Extract recognized table rows across all statement pages."""
    items: list[TransactionItem] = []
    for page in pages:
        for table in page.tables():
            if not is_transaction_table(table, layout):
                continue
            for row in table[1:]:
                item = parse_table_row(
                    row, billing_year, billing_month_num, layout, logger
                )
                if item is not None:
                    items.append(item)
    return items


def parse_text_transaction(
    match: re.Match[str],
    billing_year: int,
    billing_month_num: int,
    layout: RowLayout,
    logger: logging.Logger,
) -> TransactionItem | None:
    """Parse a standard full text row with transaction and posting dates."""
    try:
        trans_date = parse_slash_date(match.group(1), billing_year, billing_month_num)
        posting_date = parse_slash_date(match.group(2), billing_year, billing_month_num)
        merchant = match.group(3).strip()
        amount = layout.amount_parser(match.group(4))
        if trans_date is None:
            return None
        if layout.refund_predicate(match.group(0), merchant, amount):
            amount = -abs(amount)
        return TransactionItem(
            trans_date=trans_date,
            merchant=merchant,
            amount=amount,
            posting_date=posting_date,
        )
    except (ValueError, IndexError):
        logger.warning(layout.text_unparseable_warning, match.group(0))
        return None


def parse_simple_text_transaction(
    match: re.Match[str],
    billing_year: int,
    billing_month_num: int,
    layout: RowLayout,
    logger: logging.Logger,
) -> TransactionItem | None:
    """Parse a standard simple text row that has no posting date."""
    try:
        trans_date = parse_slash_date(match.group(1), billing_year, billing_month_num)
        merchant = match.group(2).strip()
        amount = layout.amount_parser(match.group(3))
        if trans_date is None:
            return None
        if layout.refund_predicate(match.group(0), merchant, amount):
            amount = -abs(amount)
        return TransactionItem(trans_date=trans_date, merchant=merchant, amount=amount)
    except (ValueError, IndexError):
        logger.warning(layout.text_unparseable_warning, match.group(0))
        return None


def extract_legacy_text_transactions(
    pages: Sequence[StatementPage],
    billing_year: int,
    billing_month_num: int,
    layout: RowLayout,
    logger: logging.Logger,
    *,
    text_transform: Callable[[str], str] | None = None,
) -> list[TransactionItem]:
    """Try the configured full-date rows, then simple rows only if none matched."""
    if layout.full_text_pattern is None or layout.simple_text_pattern is None:
        raise ValueError("RowLayout needs both standard text row patterns")

    items: list[TransactionItem] = []
    for page in pages:
        text = page.text() or ""
        if text_transform is not None:
            text = text_transform(text)
        for match in layout.full_text_pattern.finditer(text):
            item = parse_text_transaction(
                match, billing_year, billing_month_num, layout, logger
            )
            if item is not None:
                items.append(item)

    if not items:
        for page in pages:
            text = page.text() or ""
            if text_transform is not None:
                text = text_transform(text)
            for match in layout.simple_text_pattern.finditer(text):
                item = parse_simple_text_transaction(
                    match, billing_year, billing_month_num, layout, logger
                )
                if item is not None:
                    items.append(item)
    return items
