"""Shared extraction flow for a bank statement's summary fields."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from re import Pattern

from ccas.parser.base import BankParser, DueDateNotFoundError, ParseError
from ccas.parser.dates import ROC_OFFSET
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.result import (
    ForeignCurrencyBalance,
    ParseResult,
    StatementBalance,
    TransactionItem,
)
from ccas.parser.transaction_rows import RowLayout, extract_transactions_table

logger = logging.getLogger(__name__)
RE_ROC_BILLING_MONTH = re.compile(r"(\d{2,3})\s*年\s*(\d{1,2})\s*月")
RE_BILLING_MONTH = re.compile(r"(\d{4})\s*[年/]\s*(\d{1,2})\s*月?\s*(?:份|月)")


@dataclass(frozen=True)
class BillSummary:
    billing_month: str
    total_amount: int
    due_date: date | None
    due_date_estimated: bool = False
    no_payment_due: bool = False
    min_payment: int | None = None
    closing_date: date | None = None
    statement_balance: StatementBalance | None = None
    foreign_balances: tuple[ForeignCurrencyBalance, ...] = ()


@dataclass(frozen=True)
class DueDateValue:
    value: date
    estimated: bool = False


@dataclass(frozen=True)
class SummarySource:
    full_text: str
    first_page_text: str = ""
    last_page_text: str = ""

    @classmethod
    def from_pages(cls, pages: Sequence[StatementPage]) -> SummarySource:
        page_texts = tuple(page.text() for page in pages)
        return cls(
            full_text="\n".join(page_texts),
            first_page_text=page_texts[0] if page_texts else "",
            last_page_text=page_texts[-1] if page_texts else "",
        )


type BillingMonthExtractor = Callable[[SummarySource], str | None]
type DueDateExtractor = Callable[[SummarySource], date | DueDateValue | None]
type AmountExtractor = Callable[[SummarySource], int | None]


def select_consistent_statement_row(
    rows: Sequence[tuple[int, ...]], bank_code: str, billing_month: str
) -> tuple[int, ...] | None:
    """Select repeated statement rows only when all parsed amounts agree."""
    if not rows:
        return None
    first = rows[0]
    if any(row != first for row in rows[1:]):
        logger.warning(
            "%s %s 摘要列出現 %d 筆，數值不一致",
            bank_code,
            billing_month,
            len(rows),
        )
        return None
    return first


@dataclass(frozen=True)
class SummaryContext:
    statement: SummarySource
    pre_ocr: SummarySource
    total_amount: int
    due_date: date | None
    billing_month: str

    @property
    def billing_year(self) -> int:
        return billing_period(self.billing_month)[0]


@dataclass(frozen=True)
class SummaryLayout:
    billing_month_extractors: tuple[BillingMonthExtractor, ...]
    due_date_extractors: tuple[DueDateExtractor, ...]
    total_amount_extractors: tuple[AmountExtractor, ...]
    min_payment: Callable[[SummaryContext], int | None] | None = None
    closing_date: Callable[[SummaryContext], date | None] | None = None
    statement_balance: Callable[[SummaryContext], StatementBalance | None] | None = None
    foreign_balances: (
        Callable[[SummaryContext], tuple[ForeignCurrencyBalance, ...]] | None
    ) = None
    no_payment_due: Callable[[SummarySource], bool] | None = None
    """Whether the bank printed its 無需繳款 notice.

    Consulted only when no due date is found: with the notice and an amount
    due of zero or less, the statement has no due date instead of failing.
    """


type Group = str | int


def western_billing_month(pattern: Pattern[str]) -> BillingMonthExtractor:
    def extract(source: SummarySource) -> str | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        return f"{match.group(1)}-{int(match.group(2)):02d}"

    return extract


def roc_billing_month(
    pattern: Pattern[str],
    *,
    guard: bool = False,
) -> BillingMonthExtractor:
    def extract(source: SummarySource) -> str | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        roc_year = int(match.group(1))
        if guard and roc_year >= 200:
            return None
        year = roc_year + ROC_OFFSET
        return f"{year}-{int(match.group(2)):02d}"

    return extract


def western_date(pattern: Pattern[str]) -> DueDateExtractor:
    def extract(source: SummarySource) -> date | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        return date(
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
        )

    return extract


def roc_date(
    pattern: Pattern[str],
    *,
    year_group: Group = 1,
    month_group: Group = 2,
    day_group: Group = 3,
) -> DueDateExtractor:
    def extract(source: SummarySource) -> date | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        year = int(match.group(year_group))
        if year >= 200:
            return None
        return date(
            year + ROC_OFFSET,
            int(match.group(month_group)),
            int(match.group(day_group)),
        )

    return extract


def amount(
    pattern: Pattern[str],
    *,
    amount_group: Group = 1,
) -> AmountExtractor:
    def extract(source: SummarySource) -> int | None:
        match = pattern.search(source.full_text)
        if match is None:
            return None
        return int(match.group(amount_group).replace(",", ""))

    return extract


def first_value[T](
    extractors: Sequence[Callable[[SummarySource], T | None]], source: SummarySource
) -> T | None:
    for extractor in extractors:
        value = extractor(source)
        if value is not None:
            return value
    return None


def extract_bill_summary(
    source: SummarySource,
    layout: SummaryLayout,
    *,
    pre_ocr: SummarySource | None = None,
    before_optional_fields: Callable[[SummaryContext], None] | None = None,
) -> BillSummary:
    billing_month = first_value(layout.billing_month_extractors, source)
    if billing_month is None:
        raise ParseError("帳單摘要缺失", reason="找不到帳單月份")

    due_value = first_value(layout.due_date_extractors, source)
    notice_present = (
        due_value is None
        and layout.no_payment_due is not None
        and layout.no_payment_due(source)
    )
    if due_value is None and not notice_present:
        raise DueDateNotFoundError()
    due_date: date | None
    if due_value is None:
        due_date = None
        due_date_estimated = False
    elif isinstance(due_value, DueDateValue):
        due_date = due_value.value
        due_date_estimated = due_value.estimated
    else:
        due_date = due_value
        due_date_estimated = False

    total_amount = first_value(layout.total_amount_extractors, source)
    if due_date is None and (total_amount is None or total_amount > 0):
        # The notice alone is not evidence that nothing is owed.
        raise DueDateNotFoundError()
    if total_amount is None:
        raise ParseError("帳單摘要缺失", reason="找不到應繳總額")

    context = SummaryContext(
        source, pre_ocr or source, total_amount, due_date, billing_month
    )
    if before_optional_fields is not None:
        before_optional_fields(context)
    return BillSummary(
        billing_month=billing_month,
        total_amount=total_amount,
        due_date=due_date,
        due_date_estimated=due_date_estimated,
        no_payment_due=due_date is None,
        min_payment=layout.min_payment(context) if layout.min_payment else None,
        closing_date=layout.closing_date(context) if layout.closing_date else None,
        statement_balance=layout.statement_balance(context)
        if layout.statement_balance
        else None,
        foreign_balances=layout.foreign_balances(context)
        if layout.foreign_balances
        else (),
    )


def billing_period(billing_month: str) -> tuple[int, int]:
    year, month = billing_month.split("-")
    return int(year), int(month)


@dataclass(frozen=True)
class ExtractedTransactionRows:
    rows: tuple[TransactionItem, ...]
    skipped_foreign_txn_count: int = 0
    unmatched_row_count: int | None = None

    @classmethod
    def from_rows(
        cls,
        rows: Sequence[TransactionItem],
        *,
        skipped_foreign_txn_count: int = 0,
        unmatched_row_count: int | None = None,
    ) -> ExtractedTransactionRows:
        return cls(
            tuple(rows),
            skipped_foreign_txn_count=skipped_foreign_txn_count,
            unmatched_row_count=unmatched_row_count,
        )


ExtractTransactions = Callable[[int, int, date | None], ExtractedTransactionRows]


def parse_statement(
    bank_code: str,
    source: SummarySource,
    layout: SummaryLayout,
    extract_transactions: ExtractTransactions,
    *,
    pre_ocr: SummarySource | None = None,
    before_optional_fields: Callable[[SummaryContext], None] | None = None,
) -> ParseResult:
    summary = extract_bill_summary(
        source, layout, pre_ocr=pre_ocr, before_optional_fields=before_optional_fields
    )
    year, month = billing_period(summary.billing_month)
    extracted = extract_transactions(year, month, summary.closing_date)
    if summary.due_date is None and not extracted.rows:
        # Without a transaction the statement is either a 零結帳單 (which the
        # bank's zero-balance check, run inside extract_transactions, raises)
        # or an unreadable one; neither is a bill without a due date.
        raise DueDateNotFoundError()
    return ParseResult(
        bank_code=bank_code,
        billing_month=summary.billing_month,
        total_amount=summary.total_amount,
        due_date=summary.due_date,
        due_date_estimated=summary.due_date_estimated,
        no_payment_due=summary.no_payment_due,
        min_payment=summary.min_payment,
        closing_date=summary.closing_date,
        statement_balance=summary.statement_balance,
        foreign_balances=summary.foreign_balances,
        transactions=extracted.rows,
        skipped_foreign_txn_count=extracted.skipped_foreign_txn_count,
        unmatched_row_count=extracted.unmatched_row_count,
    )


class TableStatementParser(BankParser):
    summary_layout: SummaryLayout
    row_layout: RowLayout
    transaction_logger: logging.Logger
    text_fallback: Callable[[StatementPages, int, int], ExtractedTransactionRows]

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        for name in (
            "summary_layout",
            "row_layout",
            "transaction_logger",
            "text_fallback",
        ):
            if not hasattr(cls, name):
                raise TypeError(f"{cls.__name__} must declare {name}")

    def parse(self, pages: StatementPages) -> ParseResult:
        def transactions(
            year: int, month: int, _closing: date | None
        ) -> ExtractedTransactionRows:
            rows = extract_transactions_table(
                pages, year, month, self.row_layout, self.transaction_logger
            )
            if rows:
                return ExtractedTransactionRows.from_rows(rows)
            return self.text_fallback(pages, year, month)

        return parse_statement(
            self.bank_code,
            SummarySource.from_pages(pages),
            self.summary_layout,
            transactions,
        )
