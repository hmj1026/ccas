"""台新銀行 (Taishin) v1 信用卡帳單 parser。

使用 pdfplumber 解析帳單 PDF，提取帳單摘要與交易明細。
支援西元年日期格式（YYYY/MM/DD），若遇民國年則自動轉換。
"""

from __future__ import annotations

import logging
import re
from datetime import date

import pdfplumber
import pdfplumber.page

from ccas.parser.banks.ctbc_v1 import _UNREADABLE_MERCHANT_PLACEHOLDER
from ccas.parser.base import BankParser, ParseError, PdfInput
from ccas.parser.dates import (
    ROC_OFFSET,
    parse_labelled_closing_date,
    parse_mmdd,
    parse_slash_date,
)
from ccas.parser.refund_utils import (
    is_refund_merchant,
    parse_amount_cell,
    parse_optional_amount,
)
from ccas.parser.registry import registry
from ccas.parser.result import ParseResult, TransactionItem

logger = logging.getLogger(__name__)

# -- Identification patterns --

_TAISHIN_KEYWORDS = ("台新銀行", "信用卡")

# -- Summary extraction patterns --

# 帳單月份：2026年03月 or 帳單月份：2026/03
_RE_BILLING_MONTH = re.compile(r"(\d{4})\s*[年/]\s*(\d{1,2})\s*月?\s*(?:份|月)")
# 繳費截止日：2026/04/15 or 繳款截止日 113/11/27 (label may be followed
# by space instead of a colon in real TAISHIN PDFs)
_RE_DUE_DATE = re.compile(r"繳[費款]截止日[：:]?\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
# 本期累計應繳金額 35,366 (real PDF format, preferred over legacy 應繳總額)
_RE_TOTAL_AMOUNT_REAL = re.compile(r"本期累計應繳金額[：:]?\s*(?:NT\$?\s*)?([\d,]+)")
# 本期應繳總額：NT$ 12,345 or 本期應繳金額 12,345 or 應繳總額：12,345
_RE_TOTAL_AMOUNT = re.compile(r"本期應繳[總金][額額][：:]?\s*(?:NT\$?\s*)?([\d,]+)")
_RE_MIN_PAYMENT = re.compile(r"本期最低應繳金額[：:]?[ \t]*([\d,]+)")

# -- ROC date support --

_ROC_OFFSET = ROC_OFFSET
_RE_ROC_DUE_DATE = re.compile(
    r"繳[費款]截止日[：:]?\s*(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})"
)
_RE_ROC_BILLING_MONTH = re.compile(r"(\d{2,3})\s*年\s*(\d{1,2})\s*月")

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
_TAISHIN_SUMMARY_LABELS = (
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


def _parse_date(raw: str, billing_year: int, billing_month_num: int = 0) -> date | None:
    """Parse ``YYYY/MM/DD``, ROC ``YYY/MM/DD`` or ``M/D``; see ccas.parser.dates."""
    return parse_slash_date(raw, billing_year, billing_month_num)


def _parse_mmdd(raw: str, billing_year: int, billing_month_num: int = 0) -> date | None:
    """Parse a zero-padded ``MM/DD``; see ccas.parser.dates.parse_mmdd."""
    return parse_mmdd(raw, billing_year, billing_month_num)


def _extract_min_payment(text: str) -> int | None:
    match = _RE_MIN_PAYMENT.search(text)
    return parse_optional_amount(match.group(1)) if match else None


def _extract_closing_date(text: str) -> date | None:
    return parse_labelled_closing_date(text, "帳單結帳日")


class TaishinV1Parser(BankParser):
    """台新銀行信用卡帳單 v1 parser。"""

    bank_code = "TAISHIN"
    version = "v1"

    def can_parse(self, pdf_path: PdfInput) -> bool:
        """Check if PDF is a Taishin credit card statement."""
        try:
            with pdfplumber.open(pdf_path) as pdf:
                if not pdf.pages:
                    return False
                text = pdf.pages[0].extract_text() or ""
                return self._identify(text)
        except Exception:
            logger.debug("無法開啟 PDF: %s", pdf_path, exc_info=True)
            return False

    def parse(self, pdf_path: PdfInput) -> ParseResult:
        """Parse Taishin statement PDF into structured result."""
        with pdfplumber.open(pdf_path) as pdf:
            pages = pdf.pages
            summary_text = "\n".join(page.extract_text() or "" for page in pages)
            billing_month, total_amount, due_date = self._extract_summary(
                pages, full_text=summary_text
            )
            billing_year = int(billing_month.split("-")[0])
            billing_month_num = int(billing_month.split("-")[1])
            closing_date = _extract_closing_date(summary_text)
            transactions = self._extract_transactions(
                pages,
                billing_year,
                billing_month_num,
                closing_date=closing_date,
            )

        return ParseResult(
            bank_code=self.bank_code,
            billing_month=billing_month,
            total_amount=total_amount,
            due_date=due_date,
            transactions=transactions,
            min_payment=_extract_min_payment(summary_text),
            closing_date=closing_date,
        )

    def _identify(self, text: str) -> bool:
        """Check if first-page text contains Taishin statement markers."""
        return all(kw in text for kw in _TAISHIN_KEYWORDS)

    def _extract_summary(
        self, pages: list[pdfplumber.page.Page], *, full_text: str | None = None
    ) -> tuple[str, int, date]:
        """Extract billing_month, total_amount, due_date from page text.

        Raises:
            ParseError: If any mandatory summary field is missing.
        """
        if full_text is None:
            full_text = "\n".join(page.extract_text() or "" for page in pages)

        billing_month = self._extract_billing_month(full_text)
        if billing_month is None:
            raise ParseError("帳單摘要缺失", reason="找不到帳單月份")

        due_date = self._extract_due_date(full_text)
        if due_date is None:
            raise ParseError("帳單摘要缺失", reason="找不到繳費截止日")

        total_amount = self._extract_total_amount(full_text)
        if total_amount is None:
            raise ParseError("帳單摘要缺失", reason="找不到應繳總額")

        return billing_month, total_amount, due_date

    def _extract_billing_month(self, text: str) -> str | None:
        """Extract billing month from text."""
        # Try Western year first
        match = _RE_BILLING_MONTH.search(text)
        if match:
            return f"{match.group(1)}-{int(match.group(2)):02d}"
        # Try ROC year
        match = _RE_ROC_BILLING_MONTH.search(text)
        if match:
            roc_year = int(match.group(1))
            month = int(match.group(2))
            ad_year = roc_year + _ROC_OFFSET
            return f"{ad_year}-{month:02d}"
        return None

    def _extract_due_date(self, text: str) -> date | None:
        """Extract due date from text."""
        # Try Western date first
        match = _RE_DUE_DATE.search(text)
        if match:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        # Try ROC date
        match = _RE_ROC_DUE_DATE.search(text)
        if match:
            roc_year = int(match.group(1))
            if roc_year < 200:
                return date(
                    roc_year + _ROC_OFFSET,
                    int(match.group(2)),
                    int(match.group(3)),
                )
        return None

    def _extract_total_amount(self, text: str) -> int | None:
        """Extract total payable amount from text.

        Prefers the real-PDF marker ``本期累計應繳金額`` to avoid matching
        ``上期應繳總額`` (previous balance) which sits on an earlier line.
        """
        match = _RE_TOTAL_AMOUNT_REAL.search(text)
        if match:
            return int(match.group(1).replace(",", ""))
        match = _RE_TOTAL_AMOUNT.search(text)
        if not match:
            return None
        return int(match.group(1).replace(",", ""))

    def _extract_transactions(
        self,
        pages: list[pdfplumber.page.Page],
        billing_year: int,
        billing_month_num: int = 0,
        *,
        closing_date: date | None = None,
    ) -> tuple[TransactionItem, ...]:
        """Extract transaction items from all pages.

        Tries table extraction first, then text line parsing.
        """
        items = _extract_transactions_table(pages, billing_year, billing_month_num)
        if items:
            return tuple(items)

        items = _extract_transactions_real(
            pages, billing_year, closing_date=closing_date
        )
        if items:
            return tuple(items)

        items = _extract_transactions_text(pages, billing_year, billing_month_num)
        return tuple(items)


# -- Table extraction helpers --


def _extract_transactions_table(
    pages: list[pdfplumber.page.Page],
    billing_year: int,
    billing_month_num: int = 0,
) -> list[TransactionItem]:
    """Extract transactions from tables."""
    items: list[TransactionItem] = []
    for page in pages:
        for table in page.extract_tables():
            if not _is_transaction_table(table):
                continue
            for row in table[1:]:
                item = _parse_transaction_row(row, billing_year, billing_month_num)
                if item is not None:
                    items.append(item)
    return items


def _is_transaction_table(table: list[list[str | None]]) -> bool:
    """Return True if the table header contains transaction keywords."""
    if not table:
        return False
    header = [str(cell or "") for cell in table[0]]
    header_text = " ".join(header)
    return all(kw in header_text for kw in _TRANSACTION_HEADER_KEYWORDS)


def _parse_transaction_row(
    row: list[str | None],
    year: int,
    billing_month_num: int = 0,
) -> TransactionItem | None:
    """Parse a single table row into a TransactionItem.

    Expected columns: [trans_date (MM/DD), posting_date (MM/DD), card_last4,
    merchant, amount]. Rows with fewer than 5 columns fall back to
    [trans_date, merchant, amount] for 3-column tables.
    """
    try:
        cells = [str(cell or "").strip() for cell in row]
        if len(cells) >= 5:
            raw_trans_date = cells[0]
            raw_posting_date = cells[1]
            raw_card_last4 = cells[2]
            merchant = cells[3]
            raw_amount = cells[4]

            trans_date = _parse_mmdd(raw_trans_date, year, billing_month_num)
            if trans_date is None:
                trans_date = _parse_date(raw_trans_date, year, billing_month_num)
            if trans_date is None:
                logger.warning("跳過無法解析交易日的行: %s", cells)
                return None

            amount = parse_amount_cell(raw_amount)
            if is_refund_merchant(merchant):
                amount = -abs(amount)
            posting_date = _parse_mmdd(raw_posting_date, year, billing_month_num)
            if posting_date is None:
                posting_date = _parse_date(raw_posting_date, year, billing_month_num)
            is_valid_card = raw_card_last4.isdigit() and len(raw_card_last4) == 4
            card_last4 = raw_card_last4 if is_valid_card else None

            return TransactionItem(
                trans_date=trans_date,
                merchant=merchant,
                amount=amount,
                posting_date=posting_date,
                card_last4=card_last4,
            )
        if len(cells) >= 3:
            # Minimal: trans_date, merchant, amount
            raw_trans_date = cells[0]
            merchant = cells[1]
            raw_amount = cells[2]

            trans_date = _parse_mmdd(raw_trans_date, year, billing_month_num)
            if trans_date is None:
                trans_date = _parse_date(raw_trans_date, year, billing_month_num)
            if trans_date is None:
                logger.warning("跳過無法解析交易日的行: %s", cells)
                return None

            amount = parse_amount_cell(raw_amount)
            if is_refund_merchant(merchant):
                amount = -abs(amount)
            return TransactionItem(
                trans_date=trans_date,
                merchant=merchant,
                amount=amount,
            )

        logger.warning("跳過欄位不足的交易行: %s", cells)
        return None
    except (ValueError, IndexError):
        logger.warning("跳過無法解析的交易行: %s", row)
        return None


# -- Real TAISHIN text extraction (ROC year, text-based layout) --


def _extract_transactions_real(
    pages: list[pdfplumber.page.Page],
    billing_year: int,
    *,
    closing_date: date | None = None,
) -> list[TransactionItem]:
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
    for page_index, page in enumerate(pages):
        text = page.extract_text() or ""
        current_card: str | None = None
        lines = [raw_line.strip() for raw_line in text.split("\n")]
        for line_index, line in enumerate(lines):
            if not line:
                continue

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
            if not (match.group(3) or "").strip():
                previous_line = lines[line_index - 1] if line_index > 0 else ""
                if _is_taishin_merchant_name_candidate(previous_line):
                    merchant_override = previous_line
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

            item = _parse_taishin_real_transaction(
                match,
                current_card,
                merchant=merchant_override,
                page_index=page_index,
                line_index=line_index,
            )
            if item is not None:
                items.append(item)
    return items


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
        trans_date = _parse_date(match.group(1), 0)
        posting_date = _parse_date(match.group(2), 0)
        merchant_text = merchant if merchant is not None else match.group(3)
        resolved_merchant = (
            merchant_text or ""
        ).strip() or _UNREADABLE_MERCHANT_PLACEHOLDER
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


# -- Text line extraction helpers --


def _extract_transactions_text(
    pages: list[pdfplumber.page.Page],
    billing_year: int,
    billing_month_num: int = 0,
) -> list[TransactionItem]:
    """Extract transactions from text lines.

    Tries full format (date date merchant amount) across all pages first,
    then falls back to simple format (date merchant amount) if none found.
    """
    items: list[TransactionItem] = []
    for page in pages:
        text = page.extract_text() or ""
        for match in _RE_TRANSACTION_LINE.finditer(text):
            item = _parse_text_transaction(match, billing_year, billing_month_num)
            if item is not None:
                items.append(item)

    if not items:
        for page in pages:
            text = page.extract_text() or ""
            for match in _RE_TRANSACTION_LINE_SIMPLE.finditer(text):
                item = _parse_simple_text_transaction(
                    match, billing_year, billing_month_num
                )
                if item is not None:
                    items.append(item)
    return items


def _parse_text_transaction(
    match: re.Match[str],
    billing_year: int,
    billing_month_num: int = 0,
) -> TransactionItem | None:
    """Parse a full-format text transaction line."""
    try:
        trans_date = _parse_date(match.group(1), billing_year, billing_month_num)
        posting_date = _parse_date(match.group(2), billing_year, billing_month_num)
        merchant = match.group(3).strip()
        amount = int(match.group(4).replace(",", ""))

        if trans_date is None:
            return None

        if is_refund_merchant(merchant):
            amount = -abs(amount)

        return TransactionItem(
            trans_date=trans_date,
            merchant=merchant,
            amount=amount,
            posting_date=posting_date,
        )
    except (ValueError, IndexError):
        logger.warning("跳過無法解析的交易行: %s", match.group(0))
        return None


def _parse_simple_text_transaction(
    match: re.Match[str],
    billing_year: int,
    billing_month_num: int = 0,
) -> TransactionItem | None:
    """Parse a simple-format text transaction line."""
    try:
        trans_date = _parse_date(match.group(1), billing_year, billing_month_num)
        merchant = match.group(2).strip()
        amount = int(match.group(3).replace(",", ""))

        if trans_date is None:
            return None

        if is_refund_merchant(merchant):
            amount = -abs(amount)

        return TransactionItem(
            trans_date=trans_date,
            merchant=merchant,
            amount=amount,
        )
    except (ValueError, IndexError):
        logger.warning("跳過無法解析的交易行: %s", match.group(0))
        return None


# Module-level registration
registry.register(TaishinV1Parser())
