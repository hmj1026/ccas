"""台新銀行 (Taishin) v1 信用卡帳單 parser。

使用 pdfplumber 解析帳單 PDF，提取帳單摘要與交易明細。
支援西元年日期格式（YYYY/MM/DD），若遇民國年則自動轉換。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import date
from typing import TYPE_CHECKING

from ccas.parser.base import BankParser
from ccas.parser.bill_summary import (
    RE_BILLING_MONTH,
    RE_ROC_BILLING_MONTH,
    ExtractedTransactionRows,
    SummaryLayout,
    SummarySource,
    amount,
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
    parse_slash_date,
)
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.refund_utils import (
    is_refund_merchant,
    parse_amount_cell,
    parse_optional_amount,
)
from ccas.parser.registry import registry
from ccas.parser.result import StatementBalance, TransactionItem
from ccas.parser.transaction_rows import (
    UNREADABLE_MERCHANT_PLACEHOLDER,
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

if TYPE_CHECKING:
    from ccas.parser.result import ParseResult

logger = logging.getLogger(__name__)

# -- Identification patterns --

_TAISHIN_KEYWORDS = ("台新銀行", "信用卡")

# -- Summary extraction patterns --

# 繳費截止日：2026/04/15 or 繳款截止日 113/11/27 (label may be followed
# by space instead of a colon in real TAISHIN PDFs)
_RE_DUE_DATE = re.compile(r"繳[費款]截止日[：:]?\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
# 本期累計應繳金額 35,366 (real PDF format, preferred over legacy 應繳總額)
_RE_TOTAL_AMOUNT_REAL = re.compile(r"本期累計應繳金額[：:]?\s*(?:NT\$?\s*)?([\d,]+)")
# 本期應繳總額：NT$ 12,345 or 本期應繳金額 12,345 or 應繳總額：12,345
_RE_TOTAL_AMOUNT = re.compile(r"本期應繳[總金][額額][：:]?\s*(?:NT\$?\s*)?([\d,]+)")
_RE_MIN_PAYMENT = re.compile(r"本期最低應繳金額[：:]?[ \t]*([\d,]+)")
_STATEMENT_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_RE_STATEMENT_PREVIOUS = re.compile(
    rf"^[ \t]*上期應繳總額[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)
_RE_STATEMENT_PAID = re.compile(
    rf"^[ \t]*-已繳退款總額[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)
_RE_STATEMENT_NEW = re.compile(
    rf"^[ \t]*\+本期新增款項[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)
_RE_STATEMENT_TOTAL = re.compile(
    rf"^[ \t]*=本期累計應繳金額[ \t]+([+\-−－]?{_STATEMENT_AMOUNT})[ \t]*$",
    re.MULTILINE,
)

# -- ROC date support --

_ROC_OFFSET = ROC_OFFSET
_RE_ROC_DUE_DATE = re.compile(
    r"繳[費款]截止日[：:]?\s*(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})"
)

# -- Transaction patterns --

# Table-based: headers contain 交易日 and 金額
_TRANSACTION_HEADER_KEYWORDS = ("交易日", "金額")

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

_ROW_LAYOUT = RowLayout(
    header_requirements=(("交易日", "金額"),),
    row_shapes=(
        TableRowColumns(
            5, transaction_date=0, merchant=3, amount=4, posting_date=1, card_last4=2
        ),
        TableRowColumns(3, transaction_date=0, merchant=1, amount=2),
    ),
    amount_parser=parse_integer_amount,
    full_text_pattern=_RE_TRANSACTION_LINE,
    simple_text_pattern=_RE_TRANSACTION_LINE_SIMPLE,
)

# Real TAISHIN PDF line format (ROC year, two full dates, optional FX trailer):
#   108/12/27 108/12/27 您的付款已收到，謝謝您！ -18,901
#   107/11/16 108/12/19 ＰＣＨＯＭＥ１ 第 14/30 期 993 TW
#   109/01/02 109/01/06 ProDirectSoccer newt newton 3,496 0103 GB GBP 87.78
#   109/01/03 109/01/03 １０８年海外當地３％回饋金 -2
_RE_TAISHIN_TXN_REAL = re.compile(
    r"^(\d{2,3}/\d{1,2}/\d{1,2})\s+"  # trans_date (ROC/AD)
    r"(\d{2,3}/\d{1,2}/\d{1,2})\s+"  # posting_date (ROC/AD)
    r"(?:(.+?)\s+)?"  # optional merchant (non-greedy)
    r"(-?[\d,]+)"  # NT amount (may be negative)
    # Optional FX trailer: " MMDD CC CUR amount.dec" (e.g. "0103 GB GBP 87.78")
    r"(?:\s+\d{4}\s+[A-Z]{2,3}\s+[A-Z]{3}\s+-?[\d,]+\.[\d]+)?"
    # Optional 2-3 letter country code (e.g. " TW", " IE")
    r"(?:\s+[A-Z]{2,3})?"
    r"\s*$",
    re.MULTILINE,
)
_RE_TAISHIN_AMOUNT_LIKE = re.compile(r"(?<!\w)[+-]?[0-9,]+(?:\.[0-9]+)?(?!\w)")
_RE_TAISHIN_INSTALLMENT_FRAGMENT = re.compile(r"(?<!\w)[0-9]{1,2}/[0-9]{1,2}期")
_RE_TAISHIN_TRAILING_COUNTRY_TOKEN = re.compile(r"\s+/[A-Z]{2}$")
_RE_TAISHIN_INTEREST_ROW = re.compile(r"^循環信用利息\s+([\d,]+)\s*$")
_RE_TAISHIN_SPLIT_CJK_SUFFIX = re.compile(r"^[\u4e00-\u9fff](?:$|[\s/])")
_RE_TAISHIN_DATED_ROW_PREFIX = re.compile(
    r"^\d{2,3}/\d{1,2}/\d{1,2}\s+\d{2,3}/\d{1,2}/\d{1,2}(?:\s|$)"
)


_TAISHIN_UNMATCHED_ROW_POLICY = UnmatchedRowPolicy(
    date_led=_RE_TAISHIN_DATED_ROW_PREFIX,
)
_RE_TAISHIN_MONTHLY_STATEMENT_TITLE = re.compile(r"\d{2,4}年\d{1,2}月信用卡電子帳單")
_RE_TAISHIN_STATEMENT_GREETING = re.compile(
    r"親愛的[^，,]+您好[，,]以下是您\d{1,2}月份的信用卡帳單"
)
_TAISHIN_TITLE_LINES = (
    "台新銀行",
    "信用卡帳單",
    "信用卡電子帳單",
    "Taishin Bank Credit Card Statement",
    "帳務資訊",
)
_TAISHIN_SUMMARY_LABELS = frozenset(
    {
        "月份帳單",
        "帳單結帳日",
        "上期帳單結帳日",
        "繳款截止日",
        "繳費截止日",
        "本期應繳總額",
        "本期累計應繳金額",
        "本期最低應繳金額",
        "上期應繳總額",
        "本期新增款項",
        "已繳退款總額",
        "前期餘額",
        "循環信用利息",
    }
)

# 卡號末四碼:1234 or 卡號末四碼：1234
_RE_TAISHIN_CARD_LAST4 = re.compile(r"卡號末四碼[：:]\s*(\d{4})")

_TAISHIN_REAL_TRANSACTION_HEADER_LABELS = (
    "消費日",
    "入帳起息日",
    "消費明細",
    "新臺幣金額",
)


def _is_taishin_summary_line(line: str) -> bool:
    """Check statement titles, greetings, or caption labels after removing spacing."""
    normalized_line = re.sub(r"\s+", "", line)
    return (
        any(
            normalized_line == re.sub(r"\s+", "", title)
            for title in _TAISHIN_TITLE_LINES
        )
        or any(
            re.sub(r"\s+", "", label) in normalized_line
            for label in _TAISHIN_SUMMARY_LABELS
        )
        or _RE_TAISHIN_MONTHLY_STATEMENT_TITLE.fullmatch(normalized_line) is not None
        or (_RE_TAISHIN_STATEMENT_GREETING.fullmatch(normalized_line) is not None)
    )


def _is_taishin_transaction_header_line(line: str) -> bool:
    """Recognize real-text and table-style transaction column headers."""
    normalized_line = re.sub(r"\s+", "", line)
    return all(
        keyword in normalized_line for keyword in _TRANSACTION_HEADER_KEYWORDS
    ) or all(
        label in normalized_line for label in _TAISHIN_REAL_TRANSACTION_HEADER_LABELS
    )


def _is_taishin_merchant_name_candidate(line: str) -> bool:
    """Return whether a line can serve as a merchant or merchant suffix."""
    without_installment = _RE_TAISHIN_INSTALLMENT_FRAGMENT.sub("", line)
    return bool(
        line
        and _RE_TAISHIN_TXN_REAL.match(line) is None
        and _RE_TAISHIN_CARD_LAST4.search(line) is None
        and _RE_TAISHIN_AMOUNT_LIKE.search(without_installment) is None
        and not _is_taishin_summary_line(line)
        and not _is_taishin_transaction_header_line(line)
    )


def _extract_min_payment(text: str) -> int | None:
    match = _RE_MIN_PAYMENT.search(text)
    return parse_optional_amount(match.group(1)) if match else None


def _extract_closing_date(text: str) -> date | None:
    return parse_labelled_closing_date(text, "帳單結帳日")


def _extract_statement_balance(
    text: str, billing_month: str
) -> StatementBalance | None:
    patterns = (
        _RE_STATEMENT_PREVIOUS,
        _RE_STATEMENT_PAID,
        _RE_STATEMENT_NEW,
        _RE_STATEMENT_TOTAL,
    )
    values = []
    for pattern in patterns:
        rows = tuple(
            (parse_amount_cell(match.group(1)),) for match in pattern.finditer(text)
        )
        if not rows:
            logger.warning("TAISHIN %s 找不到摘要列", billing_month)
            return None
        value = select_consistent_statement_row(rows, "TAISHIN", billing_month)
        if value is None:
            return None
        values.append(value[0])
    previous, paid, new, _total = values
    return StatementBalance(
        carried_balance=previous - paid,
        new_charges=new,
        payments_received=paid,
    )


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
    total_amount_extractors=(
        amount(_RE_TOTAL_AMOUNT_REAL),
        amount(_RE_TOTAL_AMOUNT),
    ),
)


class TaishinV1Parser(BankParser):
    """台新銀行信用卡帳單 v1 parser。"""

    bank_code = "TAISHIN"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        """Check if PDF is a Taishin credit card statement."""
        try:
            return bool(pages) and self._identify(pages[0].text())
        except Exception:
            logger.debug("無法讀取帳單頁面: %s", pages.source_name, exc_info=True)
            return False

    def parse(self, pages: StatementPages) -> ParseResult:
        source = SummarySource.from_pages(pages)
        return parse_statement(
            self.bank_code,
            source,
            _SUMMARY_LAYOUT,
            lambda year, month, closing: self._extract_transactions(
                pages, year, month, closing_date=closing
            ),
        )

    def _identify(self, text: str) -> bool:
        """Check if first-page text contains Taishin statement markers."""
        return all(kw in text for kw in _TAISHIN_KEYWORDS)

    def _extract_transactions(
        self,
        pages: Sequence[StatementPage],
        billing_year: int,
        billing_month_num: int = 0,
        *,
        closing_date: date | None = None,
    ) -> ExtractedTransactionRows:
        """Extract transaction items from all pages.

        Tries table extraction first, then text line parsing.
        """
        items = extract_transactions_table(
            pages, billing_year, billing_month_num, _ROW_LAYOUT, logger
        )
        if items:
            return ExtractedTransactionRows.from_rows(items)

        items, unmatched = _extract_transactions_real(
            pages, billing_year, closing_date=closing_date
        )
        if items:
            return ExtractedTransactionRows.from_rows(
                items, unmatched_row_count=unmatched
            )

        return ExtractedTransactionRows.from_rows(
            extract_legacy_text_transactions(
                pages, billing_year, billing_month_num, _ROW_LAYOUT, logger
            ),
            unmatched_row_count=None,
        )


# -- Real TAISHIN text extraction (ROC year, text-based layout) --


def _taishin_page_line_split(text: str) -> list[str]:
    return text.split("\n")


def _extract_transactions_real(
    pages: Sequence[StatementPage],
    billing_year: int,
    *,
    closing_date: date | None = None,
) -> tuple[list[TransactionItem], int]:
    """Extract transactions from real TAISHIN PDF text format.

    Processes each page line by line so we can track the currently-active
    card (header line ``(卡號末四碼:1234)``) and attach it to following
    transaction rows. Merchant-less rows use the preceding line only when it
    passes the shared merchant-text predicate: statement titles and greetings
    must match their full-line shapes after whitespace normalization, caption
    labels match by substring, and amount-like lines, card headers, dated rows,
    and transaction column headers are rejected. A valid name may append at
    most one following line that passes the same predicate, unless that line
    belongs to the next row. Uses :data:`_RE_TAISHIN_TXN_REAL`, which tolerates
    FX trailers and country codes after the NT amount.
    """
    items: list[TransactionItem] = []
    seen_interest = False
    consumed = ConsumedStatementLines()
    line_splitter = _taishin_page_line_split
    page_lines = {
        page_index: [
            raw_line.strip() for raw_line in _taishin_page_line_split(page.text() or "")
        ]
        for page_index, page in enumerate(pages)
    }
    current_card: str | None = None
    last_page_index = -1
    for line_ctx in iter_statement_page_lines(pages, line_splitter=line_splitter):
        page_index = line_ctx.page_index
        if page_index != last_page_index:
            current_card = None
            last_page_index = page_index
        line_index = line_ctx.line_index
        line = line_ctx.stripped
        lines = page_lines[page_index]

        card_match = _RE_TAISHIN_CARD_LAST4.search(line)
        if card_match:
            current_card = card_match.group(1)
            continue

        interest_match = _RE_TAISHIN_INTEREST_ROW.match(line)
        if interest_match:
            interest_amount = int(interest_match.group(1).replace(",", ""))
            if interest_amount == 0:
                continue
            if closing_date is None:
                logger.warning(
                    "跳過無結帳日之台新循環信用利息列 (page=%d, line=%d)",
                    page_index,
                    line_index,
                )
                continue
            if not seen_interest:
                items.append(
                    TransactionItem(
                        trans_date=closing_date,
                        merchant="循環信用利息",
                        amount=interest_amount,
                        posting_date=closing_date,
                        card_last4=current_card,
                    )
                )
                consumed.consume(page_index, line_index)
                seen_interest = True
            continue

        match = _RE_TAISHIN_TXN_REAL.match(line)
        if match is None:
            if _RE_TAISHIN_DATED_ROW_PREFIX.match(line) is not None:
                logger.warning(
                    "跳過無法解析的台新交易列（格式不符, page=%d, line=%d）",
                    page_index,
                    line_index,
                )
            continue

        merchant_override: str | None = None
        merchant_line_indices: list[int] = []
        if not (match.group(3) or "").strip():
            previous_line = lines[line_index - 1] if line_index > 0 else ""
            if _is_taishin_merchant_name_candidate(previous_line):
                merchant_override = previous_line
                merchant_line_indices.append(line_index - 1)
                following_line = (
                    lines[line_index + 1] if line_index + 1 < len(lines) else ""
                )
                following_match = (
                    _RE_TAISHIN_TXN_REAL.match(lines[line_index + 2])
                    if line_index + 2 < len(lines)
                    else None
                )
                following_line_belongs_to_next_row = (
                    following_match is not None
                    and not (following_match.group(3) or "").strip()
                    and _is_taishin_merchant_name_candidate(following_line)
                )
                if (
                    _is_taishin_merchant_name_candidate(following_line)
                    and not following_line_belongs_to_next_row
                ):
                    separator = (
                        ""
                        if _RE_TAISHIN_SPLIT_CJK_SUFFIX.match(following_line)
                        else " "
                    )
                    merchant_override = _RE_TAISHIN_TRAILING_COUNTRY_TOKEN.sub(
                        "", f"{merchant_override}{separator}{following_line}"
                    )
                    merchant_line_indices.append(line_index + 1)

        item = _parse_taishin_real_transaction(
            match,
            current_card,
            merchant=merchant_override,
            page_index=page_index,
            line_index=line_index,
        )
        if item is not None:
            consumed.consume(page_index, line_index)
            for consumed_index in merchant_line_indices:
                consumed.consume(page_index, consumed_index)
            items.append(item)
    unmatched = count_unmatched_transaction_lines(
        pages,
        _TAISHIN_UNMATCHED_ROW_POLICY,
        consumed,
        line_splitter=line_splitter,
    )
    return items, unmatched


def _parse_taishin_real_transaction(
    match: re.Match[str],
    card_last4: str | None,
    merchant: str | None = None,
    *,
    page_index: int = 0,
    line_index: int = 0,
) -> TransactionItem | None:
    """Build a TransactionItem from a real-format regex match."""
    try:
        trans_date = parse_slash_date(match.group(1), 0)
        posting_date = parse_slash_date(match.group(2), 0)
        merchant_text = merchant if merchant is not None else match.group(3)
        resolved_merchant = (
            merchant_text or ""
        ).strip() or UNREADABLE_MERCHANT_PLACEHOLDER
        amount = int(match.group(4).replace(",", ""))
    except (ValueError, IndexError):
        logger.warning(
            "跳過無法解析的台新交易列 (page=%d, line=%d)",
            page_index,
            line_index,
        )
        return None

    if trans_date is None:
        logger.warning(
            "跳過無法解析的台新交易列（日期無效, page=%d, line=%d）",
            page_index,
            line_index,
        )
        return None

    # 退款商戶（退款/退費/退貨/沖銷…）保留為負數明細；負號金額本就由 regex 捕捉。
    if is_refund_merchant(resolved_merchant):
        amount = -abs(amount)

    return TransactionItem(
        trans_date=trans_date,
        merchant=resolved_merchant,
        amount=amount,
        posting_date=posting_date,
        card_last4=card_last4,
    )


# Module-level registration
registry.register(TaishinV1Parser())
