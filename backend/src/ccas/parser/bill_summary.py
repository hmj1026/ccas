"""Shared extraction flow for a bank statement's summary fields."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from re import Pattern

from ccas.parser.base import DueDateNotFoundError, ParseError
from ccas.parser.dates import ROC_OFFSET
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.result import (
    ForeignCurrencyBalance,
    ParseResult,
    StatementBalance,
    TransactionItem,
)
from ccas.parser.transaction_rows import (
    RowLayout,
    extract_legacy_text_transactions,
    extract_transactions_table,
)
from ccas.parser.zero_balance import (
    ZeroBalanceEvidence,
    raise_if_zero_balance_statement,
)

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
class CurrencySummary:
    """Balances safe to persist, and whether they account for every currency."""

    foreign_balances: tuple[ForeignCurrencyBalance, ...] = ()
    complete: bool = False


@dataclass(frozen=True)
class SummaryContext:
    statement: SummarySource
    pre_ocr: SummarySource
    total_amount: int
    due_date: date | None
    billing_month: str
    due_date_estimated: bool = False
    notice_present: bool = False
    currencies: CurrencySummary = CurrencySummary()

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
    currency_summary: Callable[[SummarySource, int], CurrencySummary] | None = None
    no_payment_due: Callable[[SummarySource], bool] | None = None
    """Whether the bank printed its 無需繳款 notice.

    Also supplies the zero-balance marker when configured: with the notice and an amount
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
) -> BillSummary:
    ctx = _summary_context(source, layout, pre_ocr)
    closing = layout.closing_date(ctx) if layout.closing_date else None
    return _complete_summary(ctx, layout, closing)


def _summary_context(
    source: SummarySource,
    layout: SummaryLayout,
    pre_ocr: SummarySource | None,
    *,
    check_zero_balance: bool = False,
) -> SummaryContext:
    billing_month = first_value(layout.billing_month_extractors, source)
    if billing_month is None:
        raise ParseError("帳單摘要缺失", reason="找不到帳單月份")

    due_value = first_value(layout.due_date_extractors, source)
    notice_present = layout.no_payment_due is not None and layout.no_payment_due(source)
    # Only a complete currency summary can establish zero balance without a notice.
    can_check_currencies = check_zero_balance and layout.currency_summary is not None
    if due_value is None and not (notice_present or can_check_currencies):
        raise DueDateNotFoundError()
    due_date = due_value.value if isinstance(due_value, DueDateValue) else due_value
    due_date_estimated = isinstance(due_value, DueDateValue) and due_value.estimated

    total_amount = first_value(layout.total_amount_extractors, source)
    if due_date is None and (
        total_amount is None
        or total_amount > 0
        or (total_amount < 0 and not notice_present)
    ):
        raise DueDateNotFoundError()
    if total_amount is None:
        raise ParseError("帳單摘要缺失", reason="找不到應繳總額")

    return SummaryContext(
        source,
        pre_ocr or source,
        total_amount,
        due_date,
        billing_month,
        due_date_estimated,
        notice_present,
        layout.currency_summary(source, total_amount)
        if layout.currency_summary
        else CurrencySummary(),
    )


def _complete_summary(
    context: SummaryContext,
    layout: SummaryLayout,
    closing: date | None,
) -> BillSummary:
    return BillSummary(
        billing_month=context.billing_month,
        total_amount=context.total_amount,
        due_date=context.due_date,
        due_date_estimated=context.due_date_estimated,
        no_payment_due=context.due_date is None,
        min_payment=layout.min_payment(context) if layout.min_payment else None,
        closing_date=closing,
        statement_balance=layout.statement_balance(context)
        if layout.statement_balance
        else None,
        foreign_balances=context.currencies.foreign_balances,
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


@dataclass(frozen=True)
class TransactionPeriod:
    year: int
    month: int
    closing_date: date | None
    latest_date: date | None = None


@dataclass(frozen=True)
class TransactionLayout:
    table: RowLayout
    text: Callable[[StatementPages, TransactionPeriod], ExtractedTransactionRows]
    logger: logging.Logger
    legacy: bool = True
    legacy_transform: Callable[[str], str] | None = None
    latest_date: Callable[[int, int, date | None], date] | None = None
    count_table_foreign: Callable[[StatementPages], int] | None = None


def _extract_rows(
    pages: StatementPages, layout: TransactionLayout, period: TransactionPeriod
) -> ExtractedTransactionRows:
    # Try each format across the whole statement before falling back.
    year, month = period.year, period.month
    if layout.latest_date:
        limit = layout.latest_date(year, month, period.closing_date)
        year, month = limit.year, limit.month
        period = TransactionPeriod(
            period.year, period.month, period.closing_date, limit
        )
    rows = extract_transactions_table(pages, year, month, layout.table, layout.logger)
    if rows:
        return ExtractedTransactionRows.from_rows(
            rows,
            skipped_foreign_txn_count=layout.count_table_foreign(pages)
            if layout.count_table_foreign
            else 0,
        )
    real = layout.text(pages, period)
    if real.rows or not layout.legacy:
        return real
    return ExtractedTransactionRows.from_rows(
        extract_legacy_text_transactions(
            pages,
            year,
            month,
            layout.table,
            layout.logger,
            text_transform=layout.legacy_transform,
        ),
        skipped_foreign_txn_count=real.skipped_foreign_txn_count,
    )


def parse_statement(
    bank_code: str,
    pages: StatementPages,
    layout: SummaryLayout,
    transactions: TransactionLayout,
    *,
    zero_balance_reason: str | None = None,
    prepare_summary: Callable[[StatementPages, SummarySource], SummarySource]
    | None = None,
) -> ParseResult:
    """Resolve zero balance before applying ADR-0005 and reading optional fields."""
    original = SummarySource.from_pages(pages)
    source = prepare_summary(pages, original) if prepare_summary else original
    ctx = _summary_context(
        source, layout, original, check_zero_balance=zero_balance_reason is not None
    )
    closing = layout.closing_date(ctx) if layout.closing_date else None
    period = TransactionPeriod(*billing_period(ctx.billing_month), closing)
    extracted = _extract_rows(pages, transactions, period)

    # Resolve a zero balance before requiring a due date or converting optional amounts.
    if zero_balance_reason is not None and ctx.total_amount == 0:
        raise_if_zero_balance_statement(
            ZeroBalanceEvidence(
                (("TWD", ctx.total_amount),)
                + tuple(
                    (balance.currency, balance.total_amount)
                    for balance in ctx.currencies.foreign_balances
                ),
                len(extracted.rows),
                extracted.skipped_foreign_txn_count,
                all_currency_amounts_due_established=ctx.currencies.complete,
                zero_balance_marker_present=ctx.notice_present,
            ),
            skip_reason=zero_balance_reason,
        )
    if ctx.due_date is None and (not ctx.notice_present or not extracted.rows):
        raise DueDateNotFoundError()
    summary = _complete_summary(ctx, layout, closing)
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
