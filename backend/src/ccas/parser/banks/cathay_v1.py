"""國泰世華銀行 (Cathay United Bank) v1 信用卡帳單 parser。

使用 pdfplumber 解析帳單 PDF，提取帳單摘要與交易明細。
支援西元年日期格式（YYYY/MM/DD），若遇民國年則自動轉換。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import date
from typing import TYPE_CHECKING

from ccas.parser.bill_summary import (
    RE_BILLING_MONTH,
    RE_ROC_BILLING_MONTH,
    ExtractedTransactionRows,
    SummaryLayout,
    TableStatementParser,
    amount,
    roc_billing_month,
    roc_date,
    select_consistent_statement_row,
    western_billing_month,
    western_date,
)
from ccas.parser.dates import (
    parse_full_date_token,
    parse_labelled_closing_date,
    parse_mmdd,
    parse_slash_date,
)
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.refund_utils import (
    is_refund_merchant,
    parse_amount_cell,
    parse_optional_amount,
)
from ccas.parser.registry import registry
from ccas.parser.result import (
    QualityFinding,
    StatementBalance,
    TransactionItem,
)
from ccas.parser.transaction_rows import (
    UNREADABLE_MERCHANT_PLACEHOLDER,
    RowLayout,
    TableRowColumns,
    extract_legacy_text_transactions,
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

# 真實 PDF page 0 收件人姓名常被 CID 字型遮蔽，且部分年份的 PDF 文字中「國泰世華」
# 被拆分成「國泰」「世華」兩段或完全消失。使用兩組鍵詞做後援：
# - 主要（112+）：「國泰」+「信用卡」
# - 備援（106 ancient）：「多利金」+「信用卡」（COSTCO 聯名卡回饋名稱，國泰世華獨有）
_CATHAY_KEYWORDS_PRIMARY = ("國泰", "信用卡")
_CATHAY_KEYWORDS_FALLBACK = ("多利金", "信用卡")

# -- Summary extraction patterns --

# 繳費截止日：2026/04/15 or 繳款截止日：2026-04-15
_RE_DUE_DATE = re.compile(r"繳[費款]截止日[：:]\s*(\d{4})[/-](\d{1,2})[/-](\d{1,2})")
# 本期應繳總額：NT$ 12,345（最精確，優先採用以避免誤抓「本期最低應繳金額」）。
_RE_TOTAL_AMOUNT_REAL = re.compile(r"本期應繳總額[：:]?\s*(?:NT\$?\s*)?([\d,]+)")
# 泛用後援：應繳總額／應繳金額。負向預看排除「最低應繳…」，避免在「最低應繳金額」
# 早於「本期應繳總額」出現時誤抓最低應繳值。
_RE_TOTAL_AMOUNT = re.compile(
    r"(?<!最低)應繳[總金][額額][：:]?\s*(?:NT\$?\s*)?([\d,]+)"
)
_RE_MIN_PAYMENT = re.compile(
    r"本期最低應繳(?:總額|金額)[：:]?[ \t]*(?:NT\$?[ \t]*)?([\d,]+)"
)
_RE_MIN_PAYMENT_LABEL = re.compile(r"新臺幣最低應繳")
_RE_MIN_PAYMENT_AMOUNT = re.compile(r"\$[ \t]*([\d,]+)[ \t]*元")
_STATEMENT_AMOUNT = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_SUMMARY_NUMBER = rf"([+\-−－]?{_STATEMENT_AMOUNT})"
_RE_STATEMENT_BALANCE_CURRENT = re.compile(
    rf"^[ \t]*新臺幣[ \t]*TWD[ \t]+{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}"
    rf"[ \t]+{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}"
    rf"[ \t]+{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}[ \t]*$",
    re.MULTILINE,
)
_RE_STATEMENT_BALANCE_OLD = re.compile(
    rf"^[ \t]*新臺幣[ \t]*\r?\n[ \t]*{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}"
    rf"[ \t]+{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}"
    rf"[ \t]+{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}[ \t]+{_SUMMARY_NUMBER}[ \t]*$",
    re.MULTILINE,
)

# -- ROC date support --

_RE_ROC_DUE_DATE = re.compile(
    r"繳[費款]截止日[：:]\s*(\d{2,3})[/-](\d{1,2})[/-](\d{1,2})"
)
# 真實 PDF：`繳款截止日(遇假日順延) 108/06/01`（無冒號，括號後空白）
_RE_ROC_DUE_DATE_PAREN = re.compile(
    r"繳款截止日\s*\(遇假日順延\)\s*(\d{2,3})/(\d{1,2})/(\d{1,2})"
)
# 真實 PDF（112+）：`帳款將於 115/04/01 (遇假日順延)` 或 `帳款將於 108/6/1 自013-...`
_RE_ROC_DUE_DATE_DEBIT = re.compile(r"帳款將於\s*(\d{2,3})/(\d{1,2})/(\d{1,2})")
_RE_ROC_CLOSING_DATE_LINE = re.compile(
    r"^[ \t]*(\d{3}/\d{1,2}/\d{1,2})[ \t]+(?:\d{1,3}(?:,\d{3})+|\d+)[ \t]*$",
    re.MULTILINE,
)
# 真實 PDF：`以下為您108年5月份的信用卡電子帳單`
_RE_ROC_BILLING_MONTH_REAL = re.compile(r"以下為您(\d{2,3})年(\d{1,2})月份")
# 真實 PDF（115+）：`信用卡帳單 115年3月`
_RE_ROC_BILLING_MONTH_HEADER = re.compile(r"信用卡帳單\s*(\d{2,3})年\s*(\d{1,2})月")
# 真實 PDF（112+）grid 佈局：結帳日與繳款截止日並排 `112/03/15 112/04/01`
_RE_ROC_CLOSING_DUE_PAIR = re.compile(
    r"^(\d{2,3})/(\d{1,2})/\d{1,2}[ \t]+(\d{2,3})/(\d{1,2})/\d{1,2}[ \t]*$",
    re.MULTILINE,
)

# -- Transaction patterns --

_TRANSACTION_HEADER_DATE_KEYWORDS = ("交易日", "消費日", "日期")
_TRANSACTION_HEADER_AMOUNT_KEYWORDS = ("金額", "新臺幣金額", "款項")

# Sections that follow the consumption table and share its date+amount shape,
# so text-line regex would otherwise mis-capture their summary rows.
_NON_TRANSACTION_SECTION_ANCHORS = (
    "帳單分期資訊",
    "台端本期帳單分期未到期本金",
    "分期交易摘要",
    "紅利點數",
    "優惠回饋",
    "本期回饋",
    "累積紅利",
    "循環信用",
)
_RE_TABLE_START_SHORT_DATE = re.compile(
    r"^[ \t]*\d{1,2}/\d{1,2}[ \t]+\d{1,2}/\d{1,2}(?:[ \t]|$)", re.MULTILINE
)


def _find_transaction_table_start(text: str) -> int:
    """Return the index where the transaction section starts on a page."""
    candidates: list[int] = []
    prev_balance_idx = text.find("上期帳單總額")
    if prev_balance_idx != -1:
        candidates.append(prev_balance_idx)
    short_date_match = _RE_TABLE_START_SHORT_DATE.search(text)
    if short_date_match is not None:
        candidates.append(short_date_match.start())
    return min(candidates) if candidates else 0


def _crop_transaction_section(text: str) -> str:
    """Truncate ``text`` at the first non-transaction anchor after table start."""
    table_start = _find_transaction_table_start(text)
    earliest = len(text)
    for anchor in _NON_TRANSACTION_SECTION_ANCHORS:
        idx = text.find(anchor, table_start)
        if idx != -1 and idx < earliest:
            earliest = idx
    return text[:earliest]


def _extract_min_payment(text: str) -> int | None:
    match = _RE_MIN_PAYMENT.search(text)
    if match is not None:
        return parse_optional_amount(match.group(1))

    # This layout prints the minimum amount, then up to two form rows, before
    # its label. Anchor on the minimum-payment label so the total-payment block
    # above it is never mistaken for the minimum.
    label = _RE_MIN_PAYMENT_LABEL.search(text)
    if label is None:
        return None

    # The amount can precede two garbled/form rows, so inspect only the three
    # lines above this label and select the nearest currency amount there.
    preceding_lines = text[: label.start()].splitlines()[-3:]
    amounts = list(_RE_MIN_PAYMENT_AMOUNT.finditer("\n".join(preceding_lines)))
    return parse_optional_amount(amounts[-1].group(1)) if amounts else None


def _extract_closing_date(
    text: str,
    *,
    page1_text: str | None = None,
    due_date: date | None = None,
) -> date | None:
    labelled_date = parse_labelled_closing_date(text, "帳單結帳日")
    if labelled_date is not None:
        return labelled_date

    # Closing date is optional metadata; unverified candidates remain absent.
    if page1_text is None or due_date is None:
        return None

    match = _RE_ROC_CLOSING_DATE_LINE.search(page1_text)
    if match is not None:
        candidate = parse_full_date_token(match.group(1))
        if candidate is None or candidate >= due_date:
            logger.debug("CATHAY closing-date fallback candidate rejected")
            return None
        return candidate

    for pair_match in _RE_ROC_CLOSING_DUE_PAIR.finditer(page1_text):
        closing_token, due_token = pair_match.group(0).split()
        pair_due = parse_full_date_token(due_token)
        if pair_due != due_date:
            continue
        candidate = parse_full_date_token(closing_token)
        if candidate is None or candidate >= due_date:
            logger.debug("CATHAY closing-date fallback candidate rejected")
            return None
        return candidate
    return None


def _extract_statement_balance(
    text: str, billing_month: str
) -> StatementBalance | None:
    rows = tuple(
        tuple(parse_amount_cell(value) for value in match.groups())
        for pattern in (_RE_STATEMENT_BALANCE_CURRENT, _RE_STATEMENT_BALANCE_OLD)
        for match in pattern.finditer(text)
    )
    if not rows:
        logger.warning("CATHAY %s 找不到摘要列", billing_month)
        return None
    values = select_consistent_statement_row(rows, "CATHAY", billing_month)
    if values is None:
        return None
    previous, paid, new, cash_advance, interest, balance_transfer, *_ = values
    return StatementBalance(
        carried_balance=previous - paid,
        new_charges=new,
        other_charges=cash_advance + interest + balance_transfer,
        payments_received=paid,
    )


# Text line-based transactions:
# YYYY/MM/DD  YYYY/MM/DD  MERCHANT  AMOUNT  (or similar)
# Also handle MM/DD format in some layouts
_RE_TRANSACTION_LINE = re.compile(
    r"^[ \t]*(\d{2,4}/\d{1,2}/\d{1,2})[ \t]+"  # trans_date
    r"(\d{2,4}/\d{1,2}/\d{1,2})[ \t]+"  # posting_date
    r"(.+?)[ \t]+"  # merchant
    r"([\d,]+)[ \t]*$",  # amount
    re.MULTILINE,
)

# Simpler line: date merchant amount (no posting date)
_RE_TRANSACTION_LINE_SIMPLE = re.compile(
    r"^[ \t]*(\d{2,4}/\d{1,2}/\d{1,2})[ \t]+"  # trans_date
    r"(.+?)[ \t]+"  # merchant
    r"([\d,]+)[ \t]*$",  # amount
    re.MULTILINE,
)

# Newer Cathay rows put the TWD amount before an optional card last4 and the
# code/country/currency fields; optional foreign-currency amount/date follow.
_RE_SHORT_DATE_TRANSACTION_LINE = re.compile(
    r"^\s*(\d{1,2}/\d{1,2})\s+"  # trans_date
    r"(\d{1,2}/\d{1,2})\s+"  # posting_date
    r"(.+?)\s+"  # merchant
    r"([+-]?\(?[\d,]+\)?)\s+"  # TWD amount
    r"(?:(\d{4})\s+)?"  # optional card last4
    r"\d{4}\s+\S+\s+\S+"  # authorization code, country, currency
    r"(?:\s+[+-]?[\d,.]+\s+\d{1,2}/\d{1,2})?\s*$",  # optional FX amount/date
    re.MULTILINE,
)
_RE_SHORT_DATE_FOREIGN_REFUND_LINE = re.compile(
    r"^\s*(\d{1,2}/\d{1,2})\s+"  # trans_date
    r"(\d{1,2}/\d{1,2})\s+"  # posting_date
    r"(.+?)\s+"  # merchant
    r"(-[\d,]+)\s+"  # negative TWD amount
    r"(\d{4})\s+\S+\s+\S+\s+"  # card last4, country, currency
    r"-[\d,.]+\s+\d{1,2}/\d{1,2}\s*$",  # negative FX amount and date
    re.MULTILINE,
)
_TRANSACTION_DATE_TOKEN = r"(?:\d{1,4}/\d{1,2}/\d{1,2}|\d{1,2}/\d{1,2})"
_RE_TRANSACTION_ROW_START = re.compile(
    rf"^\s*{_TRANSACTION_DATE_TOKEN}\s+{_TRANSACTION_DATE_TOKEN}(?:\s|$)"
)
_RE_TRANSACTION_DATE_START = re.compile(rf"^{_TRANSACTION_DATE_TOKEN}(?:\s|$)")
_RE_PAGE_HEADER_FOOTER = re.compile(
    r"^(?:第\s*\d+\s*頁|\d+\s*頁|Page(?:\s+\d+)?\b)", re.IGNORECASE
)
_RE_SHORT_DATE_NO_MERCHANT_LINE = re.compile(
    r"^[ \t]*(\d{1,2}/\d{1,2})[ \t]+"  # trans_date
    r"(\d{1,2}/\d{1,2})[ \t]+"  # posting_date
    r"([+-]?\(?[\d,]+\)?)[ \t]+"  # TWD amount
    r"(\d{4})[ \t]+"  # card last4
    r"(?:\d{4}[ \t]+)?"  # optional 4-digit mobile/auth code
    r"[A-Z]{2}[ \t]+[A-Z]{3}"  # country, currency
    r"(?:[ \t]+[\d,.]+[ \t]+\d{1,2}/\d{1,2})?[ \t]*$",  # optional FX amount/date
    re.MULTILINE,
)
_RE_SHORT_DATE_PAYMENT_LINE = re.compile(
    r"^[ \t]*(\d{1,2}/\d{1,2})[ \t]+"  # trans_date
    r"(\d{1,2}/\d{1,2})[ \t]+"  # posting_date
    r"(.+?)[ \t]+"  # payment or transfer-out description
    r"(-[\d,]+)[ \t]*$",  # signed negative amount; no trailing currency columns
    re.MULTILINE,
)
_RE_SHORT_DATE_INSTALLMENT_CURRENCY_LINE = re.compile(
    r"^[ \t]*(\d{1,2}/\d{1,2})[ \t]+"  # trans_date
    r"(\d{1,2}/\d{1,2})[ \t]+"  # posting_date
    r"(帳單分期(?:[ \t]+\d{1,2}/\d{1,2})?)[ \t]+"  # installment principal description
    r"([+-]?\(?[\d,]+\)?)[ \t]+"  # TWD amount
    r"[A-Z]{2}[ \t]+[A-Z]{3}[ \t]*$",  # country, currency without card/auth code
    re.MULTILINE,
)
_RE_SHORT_DATE_INSTALLMENT_INTEREST_LINE = re.compile(
    r"^[ \t]*(\d{1,2}/\d{1,2})[ \t]+"  # trans_date
    r"(\d{1,2}/\d{1,2})[ \t]+"  # posting_date
    r"((?:帳單|刷卡樂)分期利息(?:[ \t]+\d{1,2}/\d{1,2})?)[ \t]+"  # description
    r"([+-]?[\d,]+)(?:[ \t]+(\d{4}))?[ \t]*$",  # amount and optional card last4
    re.MULTILINE,
)
_RE_SHORT_DATE_FOREIGN_FEE_LINE = re.compile(
    r"^[ \t]*(\d{1,2}/\d{1,2})[ \t]+"  # trans_date
    r"(\d{1,2}/\d{1,2})[ \t]+"  # posting_date
    r"((?:國外交易手續費|國外退貨手續費|掛失費)(?:[ \t]+.*\S)?)[ \t]+"
    r"([+-]?\(?[\d,]+\)?)[ \t]+"  # TWD fee amount
    r"(\d{4})[ \t]*$",  # card last4
    re.MULTILINE,
)
_RE_SHORT_DATE_SPLIT_FOREIGN_FEE_LINE = re.compile(
    r"^[ \t]*(國外(?:交易|退貨)手續費[ \t]*-[ \t]*)\n"
    r"[ \t]*(\d{1,2}/\d{1,2})[ \t]+(\d{1,2}/\d{1,2})[ \t]+"
    r"([+-]?\(?[\d,]+\)?)[ \t]+(\d{4})[ \t]*\n"
    r"(?:[ \t]*([^\n]+?)[ \t]*)?$",
    re.MULTILINE,
)
_CATHAY_SHORT_DATE_ROW_PATTERNS = (
    _RE_SHORT_DATE_PAYMENT_LINE,
    _RE_SHORT_DATE_FOREIGN_FEE_LINE,
    _RE_SHORT_DATE_NO_MERCHANT_LINE,
    _RE_SHORT_DATE_FOREIGN_REFUND_LINE,
    _RE_SHORT_DATE_TRANSACTION_LINE,
    _RE_SHORT_DATE_INSTALLMENT_CURRENCY_LINE,
    _RE_SHORT_DATE_INSTALLMENT_INTEREST_LINE,
)


def _cathay_short_date_row_match(line: str) -> re.Match[str] | None:
    for pattern in _CATHAY_SHORT_DATE_ROW_PATTERNS:
        match = pattern.match(line)
        if match is not None:
            return match
    return None


def _cathay_prepare_transaction_text(_page_index: int, raw: str) -> str:
    text = _crop_transaction_section(raw)
    text = _RE_SHORT_DATE_SPLIT_FOREIGN_FEE_LINE.sub(_replace_split_foreign_fee, text)
    return _RE_CATHAY_SPLIT_FEE_NOTICE.sub(
        r"\g<dates> \g<card>年費優惠 0 \g<last4>", text
    )


_RE_CATHAY_HEADER_DATES = re.compile(r"^\d{3}/\d{2}/\d{2}\s+\d{3}/\d{2}/\d{2}$")
_CATHAY_FEE_CARD = r"(?:(?:CUBE|KOKOicash)[ \t]+卡|好市多御璽卡)"
_CATHAY_FEE_DATES = r"\d{2}/\d{2}[ \t]+\d{2}/\d{2}"
_RE_CATHAY_FEE_NOTICE = re.compile(
    rf"^{_CATHAY_FEE_DATES}\s+{_CATHAY_FEE_CARD}年費優惠\s+0\s+\d{{4}}$"
)
_RE_CATHAY_SPLIT_FEE_NOTICE = re.compile(
    rf"^[ \t]*(?P<card>{_CATHAY_FEE_CARD})年費優[ \t]*\n"
    rf"[ \t]*(?P<dates>{_CATHAY_FEE_DATES})[ \t]+0[ \t]+(?P<last4>\d{{4}})[ \t]*\n"
    r"[ \t]*惠[ \t]*$",
    re.MULTILINE,
)
_RE_CATHAY_FOREIGN_TWD_ROW = re.compile(
    r"^\d{1,2}/\d{1,2}\s+\d{1,2}/\d{1,2}\s+[A-Z]{2}\s+TWD\s+"
)
_RE_CATHAY_PAYMENT_SUMMARY_ROW = re.compile(
    r"^\d{1,2}/\d{1,2}\s+\d{1,2}/\d{1,2}\s+(?:繳款小計|正卡本期消費|上期帳單)\b"
)


def _cathay_ignorable_unmatched_line(line: str) -> bool:
    stripped = line.strip()
    return (
        _RE_CATHAY_HEADER_DATES.fullmatch(stripped) is not None
        or _RE_CATHAY_FEE_NOTICE.fullmatch(stripped) is not None
        or _RE_CATHAY_FOREIGN_TWD_ROW.match(stripped) is not None
        or _RE_CATHAY_PAYMENT_SUMMARY_ROW.match(stripped) is not None
    )


_CATHAY_UNMATCHED_ROW_POLICY = UnmatchedRowPolicy(
    date_led=_RE_TRANSACTION_ROW_START,
    ignorable_line=_cathay_ignorable_unmatched_line,
)


def _is_split_fee_merchant_tail(line: str) -> bool:
    """Accept a one-token merchant suffix, never another row or page marker."""
    tail = line.strip()
    if not tail or _RE_TRANSACTION_DATE_START.match(tail):
        return False
    if _RE_PAGE_HEADER_FOOTER.match(tail):
        return False
    if any(anchor in tail for anchor in _NON_TRANSACTION_SECTION_ANCHORS):
        return False
    allowed_punctuation = ".*#&'()+,-/_@$%"
    return (
        tail[0].isalpha()
        and not any(char.isspace() for char in tail)
        and all(char.isalnum() or char in allowed_punctuation for char in tail)
    )


def _replace_split_foreign_fee(match: re.Match[str]) -> str:
    """Join a split fee row while leaving a non-merchant next line available."""
    tail = match.group(6)
    merchant = match.group(1).rstrip()
    if tail is not None and _is_split_fee_merchant_tail(tail):
        merchant += tail.strip()

    fee_row = (
        f"{match.group(2)} {match.group(3)} {merchant} "
        f"{match.group(4)} {match.group(5)}"
    )
    if tail is not None and not _is_split_fee_merchant_tail(tail):
        return f"{fee_row}\n{tail}"
    return fee_row


def _cathay_special_row_matches(cells: list[str]) -> bool:
    matches_layout = (
        len(cells) >= 8
        and re.fullmatch(r"\d{1,2}/\d{1,2}", cells[0]) is not None
        and re.fullmatch(r"\d{1,2}/\d{1,2}", cells[1]) is not None
        and not (cells[2].isdigit() and len(cells[2]) == 4)
        and (not cells[4] or (cells[4].isdigit() and len(cells[4]) == 4))
        and cells[5].isdigit()
        and len(cells[5]) == 4
    )
    if not matches_layout:
        return False
    try:
        parse_amount_cell(cells[3])
    except ValueError:
        return False
    return True


def _parse_cathay_special_row(
    cells: list[str], billing_year: int, billing_month_num: int
) -> TransactionItem | None:
    try:
        amount = parse_amount_cell(cells[3])
    except ValueError:
        return None
    merchant = cells[2]
    if "繳款小計" in merchant:
        return None
    trans_date = parse_mmdd(cells[0], billing_year, billing_month_num)
    posting_date = parse_mmdd(cells[1], billing_year, billing_month_num)
    if trans_date is None:
        logger.warning("跳過無法解析交易日的行: %s", cells)
        return None
    if is_refund_merchant(merchant):
        amount = -abs(amount)
    return TransactionItem(
        trans_date=trans_date,
        merchant=merchant,
        amount=amount,
        posting_date=posting_date,
        card_last4=cells[4] or None,
    )


_ROW_LAYOUT = RowLayout(
    header_requirements=tuple(
        (date_keyword, amount_keyword)
        for date_keyword in _TRANSACTION_HEADER_DATE_KEYWORDS
        for amount_keyword in _TRANSACTION_HEADER_AMOUNT_KEYWORDS
    ),
    excluded_header_tokens=("分期",),
    row_shapes=(
        TableRowColumns(
            5, transaction_date=0, posting_date=1, card_last4=2, merchant=3, amount=4
        ),
        TableRowColumns(3, transaction_date=0, merchant=1, amount=2),
    ),
    amount_parser=parse_amount_cell,
    full_text_pattern=_RE_TRANSACTION_LINE,
    simple_text_pattern=_RE_TRANSACTION_LINE_SIMPLE,
    special_row_matcher=_cathay_special_row_matches,
    special_row_parser=_parse_cathay_special_row,
)


_SUMMARY_LAYOUT = SummaryLayout(
    statement_balance=lambda ctx: _extract_statement_balance(
        ctx.statement.full_text, ctx.billing_month
    ),
    min_payment=lambda ctx: _extract_min_payment(ctx.statement.full_text),
    closing_date=lambda ctx: _extract_closing_date(
        ctx.statement.full_text,
        page1_text=ctx.statement.first_page_text,
        due_date=ctx.due_date,
    ),
    billing_month_extractors=(
        western_billing_month(RE_BILLING_MONTH),
        roc_billing_month(_RE_ROC_BILLING_MONTH_REAL),
        roc_billing_month(_RE_ROC_BILLING_MONTH_HEADER),
        roc_billing_month(_RE_ROC_CLOSING_DUE_PAIR, guard=True),
        roc_billing_month(RE_ROC_BILLING_MONTH),
    ),
    due_date_extractors=(
        western_date(_RE_DUE_DATE),
        roc_date(_RE_ROC_DUE_DATE),
        roc_date(_RE_ROC_DUE_DATE_PAREN),
        roc_date(_RE_ROC_DUE_DATE_DEBIT),
    ),
    total_amount_extractors=(
        amount(_RE_TOTAL_AMOUNT_REAL),
        amount(_RE_TOTAL_AMOUNT),
    ),
)


class CathayV1Parser(TableStatementParser):
    """國泰世華銀行信用卡帳單 v1 parser。"""

    bank_code = "CATHAY"
    version = "v1"

    def can_parse(self, pages: StatementPages) -> bool:
        """Check if this is a Cathay United Bank credit card statement.

        掃描全部頁面文字，因真實 PDF page 0 的收件人姓名常被 CID 字型遮蔽，
        導致「國泰世華」關鍵字僅出現在後續頁面。
        """
        try:
            if not pages:
                return False
            text = "\n".join(page.text() for page in pages)
            return self._identify(text)
        except Exception:
            logger.debug("無法讀取帳單頁面: %s", pages.source_name, exc_info=True)
            return False

    def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
        if (
            result.bank_code == self.bank_code
            and result.total_amount != 0
            and not result.transactions
        ):
            return (
                QualityFinding("CATHAY 帳單總額非零但未擷取到交易明細", blocking=True),
            )
        return ()

    summary_layout = _SUMMARY_LAYOUT
    row_layout = _ROW_LAYOUT
    transaction_logger = logger
    text_fallback = staticmethod(
        lambda pages, year, month: _extract_transactions_text(pages, year, month)
    )

    def _identify(self, text: str) -> bool:
        """Check if text contains Cathay United Bank statement markers."""
        return all(kw in text for kw in _CATHAY_KEYWORDS_PRIMARY) or all(
            kw in text for kw in _CATHAY_KEYWORDS_FALLBACK
        )


# -- Table extraction helpers --


# -- Text line extraction helpers --


def _extract_transactions_text(
    pages: Sequence[StatementPage],
    billing_year: int,
    billing_month_num: int = 0,
) -> ExtractedTransactionRows:
    """Extract transactions from text lines.

    Explicit payment and foreign-fee descriptions use their own short row
    shapes. Purchase rows retain the existing amount-plus-currency columns.
    Unknown lines starting with a date pair emit a position-only warning.
    If no page yields any short-date row, the parser tries the older text
    formats across all pages. The fallback guard must live OUTSIDE the page
    loop — otherwise a multi-page bill whose first page is full-format would
    skip the simple-format fallback on later pages and silently drop rows.
    """
    items: list[TransactionItem] = []
    consumed = ConsumedStatementLines()
    line_splitter = str.splitlines
    for line_ctx in iter_statement_page_lines(
        pages,
        page_text_transform=_cathay_prepare_transaction_text,
        line_splitter=line_splitter,
    ):
        line = line_ctx.text
        page_index = line_ctx.page_index + 1
        line_index = line_ctx.line_index + 1
        match = _cathay_short_date_row_match(line)
        if match is None:
            if _RE_TRANSACTION_ROW_START.match(line):
                logger.warning(
                    "忽略無法辨識的交易列（頁次 %d，行次 %d）",
                    page_index,
                    line_index,
                )
            continue
        item = _parse_short_date_text_transaction(
            match, billing_year, billing_month_num
        )
        if item is not None:
            consumed.consume(line_ctx.page_index, line_ctx.line_index)
            items.append(item)
    unmatched = count_unmatched_transaction_lines(
        pages,
        _CATHAY_UNMATCHED_ROW_POLICY,
        consumed,
        page_text_transform=_cathay_prepare_transaction_text,
        line_splitter=line_splitter,
    )
    if items:
        return ExtractedTransactionRows.from_rows(items, unmatched_row_count=unmatched)

    return ExtractedTransactionRows.from_rows(
        extract_legacy_text_transactions(
            pages,
            billing_year,
            billing_month_num,
            _ROW_LAYOUT,
            logger,
            text_transform=_crop_transaction_section,
        ),
        unmatched_row_count=None,
    )


def _parse_short_date_text_transaction(
    match: re.Match[str],
    billing_year: int,
    billing_month_num: int = 0,
) -> TransactionItem | None:
    """Parse one recognized short-date Cathay row."""
    try:
        trans_date = parse_mmdd(match.group(1), billing_year, billing_month_num)
        if trans_date is None:
            trans_date = parse_slash_date(
                match.group(1), billing_year, billing_month_num
            )
        posting_date = parse_mmdd(match.group(2), billing_year, billing_month_num)
        if posting_date is None:
            posting_date = parse_slash_date(
                match.group(2), billing_year, billing_month_num
            )
        if match.re is _RE_SHORT_DATE_NO_MERCHANT_LINE:
            merchant = UNREADABLE_MERCHANT_PLACEHOLDER
            amount = parse_amount_cell(match.group(3))
            card_last4: str | None = match.group(4)
        else:
            merchant = match.group(3).strip()
            if "繳款小計" in merchant:
                return None
            amount = parse_amount_cell(match.group(4))
            card_last4 = match.group(5) if match.re.groups >= 5 else None

        if trans_date is None:
            logger.warning("跳過無法解析交易日的行: %s", match.group(0))
            return None
        if is_refund_merchant(merchant):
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
registry.register(CathayV1Parser())
