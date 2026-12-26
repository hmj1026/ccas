"""交易日期規則：從帳單月份補齊省略的年份。

信用卡帳單的消費交易常只印 ``MM/DD``。年份取自帳單月份：交易月份晚於
帳單月份時屬於前一年（例如一月帳單列出的十二月消費）。``billing_month_num``
為 0 代表帳單月份未知，此時不調整年份。

帳單月份是週期起始月的銀行（玉山）不適用上述規則，改由
``parse_mmdd_on_or_before`` 以結帳日為上限補年。

明示年份（西元或民國）的日期照寫入值解析，不做跨年調整；民國年（< 200）
加 1911 轉為西元。

各銀行 parser 只負責辨識欄位與日期格式，年份補齊與曆日有效性集中於此。
"""

from __future__ import annotations

import re
from datetime import date

ROC_OFFSET = 1911
_ROC_YEAR_LIMIT = 200

_MMDD_PATTERN = re.compile(r"^(\d{2})/(\d{2})$")
"""補零的 ``MM/DD``；表格欄位使用的嚴格格式。"""

_LABELLED_CLOSING_DATE_VALUE = re.compile(
    r"(?P<date>(?:[0-9]{4}|[0-9]{2,3})/[0-9]{1,2}/[0-9]{1,2})"
    r"(?=$|[ \t\r\n，,。；;：:])"
)
_MIN_STATEMENT_ROC_YEAR = 50


def resolve_year(month: int, billing_year: int, billing_month_num: int) -> int:
    """省略年份的交易月份 → 西元年。"""
    if billing_month_num > 0 and month > billing_month_num:
        return billing_year - 1
    return billing_year


def to_ad_year(year: int) -> int:
    """民國年（< 200）轉西元年；西元年原樣回傳。"""
    return year + ROC_OFFSET if year < _ROC_YEAR_LIMIT else year


def _mmdd_date(month: int, day: int, billing_year: int, billing_month_num: int) -> date:
    """組出省略年份的日期；不存在的曆日拋出 ``ValueError``。"""
    return date(resolve_year(month, billing_year, billing_month_num), month, day)


def parse_mmdd(raw: str, billing_year: int, billing_month_num: int = 0) -> date | None:
    """嚴格解析 ``MM/DD``。

    格式不符回 ``None``；格式相符但曆日不存在（如 02/30）拋出 ``ValueError``，
    由呼叫端決定略過該列或視為錯誤。
    """
    match = _MMDD_PATTERN.match(raw)
    if not match:
        return None
    return _mmdd_date(
        int(match.group(1)), int(match.group(2)), billing_year, billing_month_num
    )


def parse_mmdd_loose(
    raw: str, billing_year: int, billing_month_num: int = 0
) -> date | None:
    """寬鬆解析 ``M/D`` 或 ``MM/DD``；任何無法解析的輸入回 ``None``。"""
    parts = raw.split("/")
    if len(parts) != 2:
        return None
    try:
        return _mmdd_date(int(parts[0]), int(parts[1]), billing_year, billing_month_num)
    except ValueError:
        return None


def parse_mmdd_on_or_before(raw: str, latest: date) -> date | None:
    """解析 ``M/D``，取不晚於 ``latest`` 的最近一年；無法解析回 ``None``。"""
    parts = raw.split("/")
    if len(parts) != 2:
        return None
    try:
        month, day = int(parts[0]), int(parts[1])
        year = latest.year - ((month, day) > (latest.month, latest.day))
        return date(year, month, day)
    except ValueError:
        return None


def parse_slash_date(
    raw: str, billing_year: int, billing_month_num: int = 0
) -> date | None:
    """解析 ``YYYY/MM/DD``、民國 ``YYY/MM/DD`` 或 ``M/D``；無法解析回 ``None``。"""
    parts = raw.split("/")
    if len(parts) == 2:
        return parse_mmdd_loose(raw, billing_year, billing_month_num)
    if len(parts) != 3:
        return None
    try:
        year, month, day = (int(p) for p in parts)
        return date(to_ad_year(year), month, day)
    except ValueError:
        return None


def parse_full_date_token(raw_date: str) -> date | None:
    """Parse a complete ROC or Gregorian date token, otherwise return ``None``.

    ROC years follow the statement-era range (50–199); Gregorian years must
    contain exactly four digits.
    """
    match = _LABELLED_CLOSING_DATE_VALUE.fullmatch(raw_date)
    if match is None:
        return None

    year_text, month_text, day_text = match.group("date").split("/")
    year = int(year_text)
    if len(year_text) in (2, 3):
        if not _MIN_STATEMENT_ROC_YEAR <= year < _ROC_YEAR_LIMIT:
            return None
        year += ROC_OFFSET
    elif len(year_text) != 4:
        return None

    try:
        return date(year, int(month_text), int(day_text))
    except ValueError:
        return None


def parse_labelled_closing_date(text: str, label: str) -> date | None:
    """Extract a same-line labelled closing date in ROC or Gregorian format.

    ROC dates follow the statement-era range (50–199) used by this parser;
    Gregorian dates must contain exactly four year digits. The complete date
    token is validated so malformed or partial values return ``None``.
    """
    label_pattern = re.compile(
        rf"{re.escape(label)}[：:]?[ \t]*{_LABELLED_CLOSING_DATE_VALUE.pattern}"
    )
    match = label_pattern.search(text)
    if match is None:
        return None

    return parse_full_date_token(match.group("date"))
