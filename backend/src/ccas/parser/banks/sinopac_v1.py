"""永豐銀行 (SinoPac) v1 信用卡帳單 parser。

使用 pdfplumber 解析帳單 PDF，提取帳單摘要與交易明細。
支援西元年日期格式（YYYY/MM/DD），若遇民國年則自動轉換。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import date
from functools import partial

from ccas.parser.base import ParseError
from ccas.parser.bill_summary import (
    RE_BILLING_MONTH,
    RE_ROC_BILLING_MONTH,
    ExtractedTransactionRows,
    SummaryLayout,
    SummarySource,
    TableStatementParser,
    billing_period,
    first_value,
    parse_statement,
    roc_billing_month,
    roc_date,
    select_consistent_statement_row,
    western_billing_month,
    western_date,
)
from ccas.parser.dates import (
    ROC_OFFSET,
    parse_labelled_closing_date,
    parse_mmdd,
)
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.refund_utils import (
    SINOPAC_EXTRA_REFUND_KEYWORDS,
    is_refund_row,
    parse_amount_cell,
    parse_optional_amount,
)
from ccas.parser.registry import registry
from ccas.parser.result import StatementBalance, TransactionItem
from ccas.parser.skipped_foreign_quality import SkippedForeignTxnQualityMixin
from ccas.parser.transaction_rows import (
    RowLayout,
    TableRowColumns,
    extract_legacy_text_transactions,
    extract_transactions_table,
    parse_integer_amount,
)
from ccas.parser.unmatched_transaction_rows import (
    ConsumedStatementLines,
    UnmatchedRowPolicy,
    count_unmatched_transaction_lines,
    iter_statement_page_lines,
)
from ccas.parser.zero_balance import (
    ZeroBalanceEvidence,
    raise_if_zero_balance_statement,
)

logger = logging.getLogger(__name__)

# -- Identification patterns --

_SINOPAC_KEYWORDS = ("永豐銀行", "信用卡")

# -- Summary extraction patterns --

# 繳費截止日：2026/04/15 or 繳款截止日 2026-04-15 (colon optional — real
# SINOPAC PDFs omit it, e.g. "您的繳款截止日2026/03/27").
_RE_DUE_DATE = re.compile(r"繳[費款]截止日[：:]?\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
# 本期應繳總額：NT$ 12,345 or 本期應繳金額 12,345 or 應繳總額：12,345
_RE_TOTAL_AMOUNT = re.compile(
    r"(?:本期)?應繳[總金][額額][：:]?\s*(?:NT\$?\s*)?([\d,]+)"
)
# Real-PDF summary row: "臺幣 上期 已繳 新增 循環 違約 本期應繳 最低" — 7 numeric
# columns following the 臺幣 literal, with the 6th being 本期應繳總金額 (index 5).
_RE_SUMMARY_ROW = re.compile(
    r"臺幣\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)"
)
_STATEMENT_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_RE_STATEMENT_BALANCE = re.compile(
    rf"^[ \t]*臺幣[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})"
    rf"[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)
_RE_SINOPAC_MIN_PAYMENT = re.compile(
    r"本期最低應繳金額[^\n]*\r?\n[ \t]*臺幣[ \t]+"
    r"([+-]?[\d,]+(?:[ \t]+[+-]?[\d,]+)*)"
)
_SINOPAC_ZERO_BALANCE_MARKER = "無需繳款"
_SINOPAC_ZERO_BALANCE_SKIP_REASON = "SINOPAC 無消費帳單無 due_date 與金額，略過"


def _sinopac_zero_balance_evidence(
    source: SummarySource,
    transactions: Sequence[TransactionItem],
    skipped_foreign: int,
) -> ZeroBalanceEvidence | None:
    if _SINOPAC_ZERO_BALANCE_MARKER not in source.full_text:
        return None
    total_amount = _sinopac_total_amount(source)
    if total_amount is None:
        return None
    return ZeroBalanceEvidence(
        currency_amounts_due=(("TWD", total_amount),),
        transaction_count=len(transactions),
        skipped_foreign_consumer_count=skipped_foreign,
        all_currency_amounts_due_established=False,
        zero_balance_marker_present=True,
    )


def _sinopac_raise_if_zero_balance(
    source: SummarySource,
    transactions: Sequence[TransactionItem],
    skipped_foreign: int,
) -> None:
    evidence = _sinopac_zero_balance_evidence(source, transactions, skipped_foreign)
    if evidence is not None:
        raise_if_zero_balance_statement(
            evidence, skip_reason=_SINOPAC_ZERO_BALANCE_SKIP_REASON
        )


# -- ROC date support --

_ROC_OFFSET = ROC_OFFSET
_RE_ROC_DUE_DATE = re.compile(
    r"繳[費款]截止日[：:]\s*(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})"
)

# -- Transaction patterns --

# Real-PDF transaction line: MM/DD MM/DD [optional 4-digit card] merchant amount
# e.g. "02/18 02/24 4300 悠遊卡自動加值─台北捷 500"
#      "03/05 03/05 永豐自扣已入帳，謝謝！ -7,147"
_RE_SINOPAC_REAL_TXN = re.compile(
    r"^(\d{1,2}/\d{1,2})\s+(\d{1,2}/\d{1,2})\s+"
    r"(?:(\d{4})\s+)?"  # optional card_last4
    r"(.+?)\s+(-?[\d,]+)"
    r"(?:\s+\d{1,2}/\d{1,2}\s+[A-Z]{3}[\d,]+\.\d+)?\s*$",
    re.MULTILINE,
)
_RE_SINOPAC_INSTALLMENT_PERIOD = re.compile(
    r"(?P<total>[0-9]{1,2})\s*-\s*(?P<current>[0-9]{1,2})\s*期\s*[:：]"
)
# Real SINOPAC installment amounts use ASCII digits, no leading zero, and
# comma groups for thousands; merchant codes do not match this shape.
_RE_SINOPAC_INSTALLMENT_AMOUNT = re.compile(r"-?[1-9][0-9]{0,2}(?:,[0-9]{3})*")

_FOREIGN_CURRENCY_LABELS = frozenset(
    {
        "美元",
        "日圓",
        "歐元",
        "英鎊",
        "澳幣",
        "人民幣",
        "港幣",
        "加幣",
        "新加坡幣",
        "紐幣",
        "瑞士法郎",
        "泰銖",
        "韓元",
    }
)
_FOREIGN_SECTION_END_MARKER = "您的正卡，本期應繳金額合計"
_TWD_SECTION_LABEL = "臺幣"
_AMOUNT_CURRENCIES = "|".join(sorted(_FOREIGN_CURRENCY_LABELS | {_TWD_SECTION_LABEL}))
_RE_AMOUNT_HEADER = re.compile(
    r"^消費日\s+(?:入帳起息日\s+卡號末四碼\s+)?帳單說明\s+"
    rf"(?P<currency>{_AMOUNT_CURRENCIES})金額(?:\s|$)"
)
_RE_DATED_ROW_PREFIX = re.compile(r"^\d{1,2}/\d{1,2}\s+\d{1,2}/\d{1,2}\b")


_SINOPAC_UNMATCHED_ROW_POLICY = UnmatchedRowPolicy(
    date_led=_RE_DATED_ROW_PREFIX,
)

# Text line-based transactions:
# YYYY/MM/DD  YYYY/MM/DD  MERCHANT  AMOUNT  (or similar)
# Also handle MM/DD format in some layouts
_RE_TRANSACTION_LINE = re.compile(
    r"(\d{2,4}/\d{1,2}/\d{1,2})\s+"  # trans_date
    r"(\d{2,4}/\d{1,2}/\d{1,2})\s+"  # posting_date
    r"(.+?)\s+"  # merchant
    r"([\d,]+)\s*$",  # amount
    re.MULTILINE,
)

# Simpler line: date merchant amount (no posting date)
_RE_TRANSACTION_LINE_SIMPLE = re.compile(
    r"(\d{2,4}/\d{1,2}/\d{1,2})\s+"  # trans_date
    r"(.+?)\s+"  # merchant
    r"([\d,]+)\s*$",  # amount
    re.MULTILINE,
)

# 永豐自扣（自動扣款入帳）為永豐專屬措辭，以 extra_keywords 補充至共用退款判定。
_ROW_LAYOUT = RowLayout(
    header_requirements=(("交易日", "金額"), ("入帳", "臺幣金額")),
    row_shapes=(
        TableRowColumns(
            5, transaction_date=0, merchant=3, amount=4, posting_date=1, card_last4=2
        ),
        TableRowColumns(3, transaction_date=0, merchant=1, amount=2),
    ),
    amount_parser=parse_integer_amount,
    refund_predicate=partial(
        is_refund_row, extra_keywords=SINOPAC_EXTRA_REFUND_KEYWORDS
    ),
    full_text_pattern=_RE_TRANSACTION_LINE,
    simple_text_pattern=_RE_TRANSACTION_LINE_SIMPLE,
)


def _extract_min_payment(text: str) -> int | None:
    match = _RE_SINOPAC_MIN_PAYMENT.search(text)
    if match is None:
        return None
    amounts = match.group(1).split()
    return parse_optional_amount(amounts[-1]) if amounts else None


def _extract_closing_date(text: str) -> date | None:
    return parse_labelled_closing_date(text, "結帳日")


def _extract_statement_balance(
    text: str, billing_month: str
) -> StatementBalance | None:
    rows = tuple(
        tuple(parse_amount_cell(value) for value in match.groups())
        for match in _RE_STATEMENT_BALANCE.finditer(text)
    )
    if not rows:
        logger.warning("SINOPAC %s 找不到摘要列", billing_month)
        return None
    values = select_consistent_statement_row(rows, "SINOPAC", billing_month)
    if values is None:
        return None
    previous, paid, new, interest, penalty, _total, _minimum = values
    return StatementBalance(
        carried_balance=previous - paid,
        new_charges=new,
        other_charges=interest + penalty,
        payments_received=paid,
    )


def _sinopac_total_amount(source: SummarySource) -> int | None:
    text = source.full_text
    row_match = _RE_SUMMARY_ROW.search(text)
    if row_match is not None:
        line_start = text.rfind("\n", 0, row_match.start()) + 1
        line_end = text.find("\n", row_match.end())
        matched_line = (
            text[line_start:] if line_end == -1 else text[line_start:line_end]
        )
        numeric_columns = re.findall(r"[\d,]+", matched_line)
        if len(numeric_columns) == 7:
            return int(row_match.group(6).replace(",", ""))
        logger.warning(
            "SINOPAC 摘要列欄位數異常（預期 7、實得 %d），改用 keyword 取金額。",
            len(numeric_columns),
        )
    match = _RE_TOTAL_AMOUNT.search(text)
    return int(match.group(1).replace(",", "")) if match else None


_SUMMARY_LAYOUT = SummaryLayout(
    statement_balance=lambda ctx: _extract_statement_balance(
        ctx.statement.full_text, ctx.billing_month
    ),
    min_payment=lambda ctx: _extract_min_payment(ctx.statement.full_text),
    closing_date=lambda ctx: _extract_closing_date(ctx.statement.full_text),
    billing_month_extractors=(
        western_billing_month(RE_BILLING_MONTH),
        roc_billing_month(RE_ROC_BILLING_MONTH),
    ),
    due_date_extractors=(
        western_date(_RE_DUE_DATE),
        roc_date(_RE_ROC_DUE_DATE),
    ),
    total_amount_extractors=(_sinopac_total_amount,),
)


class SinopacV1Parser(SkippedForeignTxnQualityMixin, TableStatementParser):
    """永豐銀行信用卡帳單 v1 parser。"""

    bank_code = "SINOPAC"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        """Check if PDF is a SinoPac credit card statement."""
        try:
            if not pages:
                return False
            return self._identify(pages[0].text())
        except Exception:
            logger.debug("無法讀取帳單頁面: %s", pages.source_name, exc_info=True)
            return False

    summary_layout = _SUMMARY_LAYOUT
    row_layout = _ROW_LAYOUT
    transaction_logger = logger
    text_fallback = staticmethod(
        lambda pages, year, month: _extract_transactions_text(pages, year, month)
    )

    def _extract_sinopac_transactions(
        self, pages: StatementPages, year: int, month: int
    ) -> ExtractedTransactionRows:
        rows = extract_transactions_table(
            pages, year, month, self.row_layout, self.transaction_logger
        )
        if rows:
            return ExtractedTransactionRows.from_rows(rows)
        return _extract_transactions_text(pages, year, month)

    def parse(self, pages: StatementPages):
        source = SummarySource.from_pages(pages)
        skipped_foreign_rows = 0

        def extract_transactions(
            year: int, month: int, _closing: date | None
        ) -> ExtractedTransactionRows:
            nonlocal skipped_foreign_rows
            extracted = self._extract_sinopac_transactions(pages, year, month)
            skipped_foreign_rows = extracted.skipped_foreign_txn_count
            return extracted

        try:
            result = parse_statement(
                self.bank_code,
                source,
                self.summary_layout,
                extract_transactions,
            )
        except ParseError as exc:
            if "找不到繳費截止日" not in exc.message:
                raise
            billing_month = first_value(
                self.summary_layout.billing_month_extractors, source
            )
            if billing_month is None or _sinopac_total_amount(source) is None:
                raise
            year, month = billing_period(billing_month)
            extracted = self._extract_sinopac_transactions(pages, year, month)
            _sinopac_raise_if_zero_balance(
                source, extracted.rows, extracted.skipped_foreign_txn_count
            )
            raise
        _sinopac_raise_if_zero_balance(
            source, result.transactions, skipped_foreign_rows
        )
        return result

    def _identify(self, text: str) -> bool:
        """Check if first-page text contains SinoPac statement markers."""
        return all(kw in text for kw in _SINOPAC_KEYWORDS)


# -- Table extraction helpers --


# -- Text line extraction helpers --


def _extract_transactions_text(
    pages: Sequence[StatementPage],
    billing_year: int,
    billing_month_num: int = 0,
) -> ExtractedTransactionRows:
    """Extract transactions from text lines.

    Tries the real-PDF MM/DD format first (covers all production SINOPAC
    bills), then falls back to legacy YYYY/MM/DD patterns for back-compat
    with older fixtures.
    """
    # Three fallback tiers for mutually-exclusive PDF formats. Each tier scans
    # ALL pages before the next tier's guard is evaluated — guards must live
    # outside the page loop, otherwise a multi-page bill that matched an earlier
    # tier on page 1 would silently skip later pages' rows.
    items: list[TransactionItem] = []
    skipped_foreign_total = 0

    # Tier 1: real-PDF MM/DD format (covers all production SINOPAC bills).
    foreign_currency: str | None = None
    foreign_skipped = 0
    consumed = ConsumedStatementLines()

    def _flush_foreign_warning() -> None:
        nonlocal foreign_currency, foreign_skipped, skipped_foreign_total
        if foreign_currency is not None and foreign_skipped > 0:
            skipped_foreign_total += foreign_skipped
            logger.warning(
                "略過永豐外幣帳單區塊 (%s): 共 %d 筆交易",
                foreign_currency,
                foreign_skipped,
            )
        foreign_currency = None
        foreign_skipped = 0

    line_splitter = str.splitlines
    for line_ctx in iter_statement_page_lines(pages, line_splitter=line_splitter):
        page_index = line_ctx.page_index
        line_index = line_ctx.line_index
        line = line_ctx.text
        stripped = line_ctx.stripped
        header = _RE_AMOUNT_HEADER.match(stripped)
        label = header["currency"] if header else stripped
        if label in _FOREIGN_CURRENCY_LABELS:
            if label != foreign_currency:
                _flush_foreign_warning()
                foreign_currency = label
            continue
        if label == _TWD_SECTION_LABEL or _FOREIGN_SECTION_END_MARKER in stripped:
            _flush_foreign_warning()
            continue
        if foreign_currency is not None:
            if _RE_DATED_ROW_PREFIX.match(stripped):
                foreign_skipped += 1
                consumed.consume(page_index, line_index)
            continue

        match = _RE_SINOPAC_REAL_TXN.match(line)
        if match is not None:
            item = _parse_real_text_transaction(match, billing_year, billing_month_num)
            if item is not None:
                consumed.consume(page_index, line_index)
                items.append(item)
    _flush_foreign_warning()

    unmatched = count_unmatched_transaction_lines(
        pages,
        _SINOPAC_UNMATCHED_ROW_POLICY,
        consumed,
        line_splitter=line_splitter,
    )
    if items:
        return ExtractedTransactionRows.from_rows(
            items,
            unmatched_row_count=unmatched,
            skipped_foreign_txn_count=skipped_foreign_total,
        )
    return ExtractedTransactionRows.from_rows(
        extract_legacy_text_transactions(
            pages, billing_year, billing_month_num, _ROW_LAYOUT, logger
        ),
        unmatched_row_count=None,
        skipped_foreign_txn_count=skipped_foreign_total,
    )


def _parse_real_text_transaction(
    match: re.Match[str],
    billing_year: int,
    billing_month_num: int = 0,
) -> TransactionItem | None:
    """Parse a real SINOPAC MM/DD formatted text transaction line."""
    try:
        trans_date = parse_mmdd(match.group(1), billing_year, billing_month_num)
        posting_date = parse_mmdd(match.group(2), billing_year, billing_month_num)
        card_last4 = match.group(3)
        merchant = match.group(4).strip()
        amount = int(match.group(5).replace(",", ""))

        installment = _RE_SINOPAC_INSTALLMENT_PERIOD.match(merchant)
        installment_current = (
            int(installment.group("current")) if installment is not None else None
        )
        installment_total = (
            int(installment.group("total")) if installment is not None else None
        )
        if (
            installment is not None
            and installment_current is not None
            and installment_total is not None
            and installment_current < installment_total
        ):
            # On non-final installments the final two numeric columns are the
            # current amount and the remaining installment balance. The general
            # row regex treats the latter as amount and leaves the former in the
            # merchant text; move it only when it matches SINOPAC's printed amount.
            current_amount = re.search(r"\s+(-?[0-9,]+)$", merchant)
            if current_amount is not None and _RE_SINOPAC_INSTALLMENT_AMOUNT.fullmatch(
                current_amount.group(1)
            ):
                merchant = merchant[: current_amount.start()].rstrip()
                amount = int(current_amount.group(1).replace(",", ""))
            else:
                logger.warning(
                    "SINOPAC 非末期分期列無法辨識當期金額（期數 %d/%d）",
                    installment_current,
                    installment_total,
                )

        if trans_date is None:
            return None

        # Skip summary/totals rows like "您的正卡，本期應繳金額合計 12,579"
        if "本期應繳金額合計" in merchant or "小計" in merchant:
            return None

        # 退款 / 回饋 / 沖銷：保留為負數明細（利於對帳），而非整筆丟棄（R26）。
        if is_refund_row(
            match.group(0),
            merchant,
            amount,
            extra_keywords=SINOPAC_EXTRA_REFUND_KEYWORDS,
        ):
            amount = -abs(amount)

        return TransactionItem(
            trans_date=trans_date,
            merchant=merchant,
            amount=amount,
            posting_date=posting_date,
            card_last4=card_last4,
        )
    except (ValueError, IndexError):
        logger.warning("跳過無法解析的交易行: %s", match.group(0))
        return None


# Module-level registration
registry.register(SinopacV1Parser())
