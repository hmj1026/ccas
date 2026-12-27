"""Fixture-backed coverage for optional Bill summary metadata extraction."""

from __future__ import annotations

from datetime import date

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.banks.cathay_v1 import (
    _extract_closing_date as extract_cathay_closing_date,
)
from ccas.parser.banks.cathay_v1 import (
    _extract_min_payment as extract_cathay_min_payment,
)
from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
from ccas.parser.banks.esun_v1 import EsunV1Parser
from ccas.parser.banks.fubon_v1 import FubonV1Parser
from ccas.parser.banks.fubon_v1 import (
    _extract_closing_date as extract_fubon_closing_date,
)
from ccas.parser.banks.sinopac_v1 import SinopacV1Parser
from ccas.parser.banks.sinopac_v1 import (
    _extract_closing_date as extract_sinopac_closing_date,
)
from ccas.parser.banks.taishin_v1 import TaishinV1Parser
from ccas.parser.banks.ubot_v1 import UbotV1Parser
from ccas.parser.base import BankParser
from ccas.parser.result import ParseResult

from .conftest import (
    CATHAY_REAL_GRID_TEXT,
    CATHAY_REAL_OLD_TEXT,
    CATHAY_SHORT_DATE_PAYMENT_SLIP_TEXT,
    CTBC_FIRST_PAGE_TEXT,
    ESUN_REAL_PAGE0_TEXT,
    ESUN_REAL_PAGE1_TEXT,
    ESUN_REAL_PAGE2_TEXT,
    FUBON_REAL_PAGE1_TEXT,
    FUBON_REAL_PAGE2_TEXT,
    SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT,
    SINOPAC_REAL_TXN_PAGE_TEXT,
    SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT,
    TAISHIN_REAL_SUMMARY_TEXT,
    TAISHIN_REAL_TRANSACTIONS_TEXT,
    UBOT_REAL_SUMMARY_TEXT,
    UBOT_REAL_TRANSACTIONS_TEXT,
    make_mock_page,
    make_statement_pages,
)


def _parse_with_texts(parser: BankParser, page_texts: tuple[str, ...]) -> ParseResult:
    pages = make_statement_pages(*(make_mock_page(text) for text in page_texts))
    return parser.parse(pages)


def _replace_page_texts(
    page_texts: tuple[str, ...], old: str, new: str
) -> tuple[str, ...]:
    replaced = tuple(
        text.replace(old, new, 1) if old in text else text for text in page_texts
    )
    if replaced == page_texts:
        raise AssertionError(f"fixture text not found: {old!r}")
    return replaced


def test_parsers_extract_fixture_supported_summary_metadata() -> None:
    cases: tuple[
        tuple[str, BankParser, tuple[str, ...], int | None, date | None], ...
    ] = (
        (
            "cathay-roc-summary",
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            2715,
            date(2019, 5, 15),
        ),
        (
            "ctbc-labeled-gregorian-close-date",
            CtbcV1Parser(),
            (CTBC_FIRST_PAGE_TEXT,),
            None,
            date(2026, 3, 25),
        ),
        (
            "esun-minimum-without-labeled-close-date",
            EsunV1Parser(),
            (ESUN_REAL_PAGE0_TEXT, ESUN_REAL_PAGE1_TEXT, ESUN_REAL_PAGE2_TEXT),
            2692,
            None,
        ),
        (
            "fubon-roc-table-close-date",
            FubonV1Parser(),
            (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT),
            None,
            date(2026, 4, 8),
        ),
        (
            "sinopac-gregorian-summary",
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            1311,
            date(2026, 3, 12),
        ),
        (
            "taishin-roc-summary",
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            5234,
            date(2020, 1, 12),
        ),
        (
            "ubot-interest-rate-row-closing-date",
            UbotV1Parser(),
            (UBOT_REAL_SUMMARY_TEXT, UBOT_REAL_TRANSACTIONS_TEXT),
            6850,
            date(2026, 1, 27),
        ),
    )
    for label, parser, page_texts, min_payment, closing_date in cases:
        result = _parse_with_texts(parser, page_texts)
        assert result.min_payment == min_payment, f"case {label!r}: min_payment"
        assert result.closing_date == closing_date, f"case {label!r}: closing_date"
        assert result.needs_review is False, f"case {label!r}: needs_review"
        assert result.parse_confidence == 1.0, f"case {label!r}: parse_confidence"

    # Cathay grid two-date row, short-date payment slip, and same-line formats
    grid_result = _parse_with_texts(CathayV1Parser(), (CATHAY_REAL_GRID_TEXT,))
    assert grid_result.closing_date == date(2023, 3, 15)
    assert grid_result.needs_review is False
    assert grid_result.parse_confidence == 1.0

    assert extract_cathay_min_payment(CATHAY_SHORT_DATE_PAYMENT_SLIP_TEXT) == 1250
    assert extract_cathay_closing_date(CATHAY_SHORT_DATE_PAYMENT_SLIP_TEXT) is None
    assert extract_cathay_min_payment(CATHAY_REAL_OLD_TEXT) == 2715
    assert extract_cathay_min_payment("本期最低應繳金額 NT 2,715") == 2715

    # Sinopac zero-balance fixture keeps labeled closing date
    assert extract_sinopac_closing_date(SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT) == date(
        2021, 5, 12
    )

    # Fubon reordered header maps closing date by column
    header_old = (
        "帳單年月 信用額度 國內預借現金額度 帳單結帳日 繳款截止日 循環信用利率\n"
        "115/04 200,000 20,000 115/04/08 115/04/24 3.80%"
    )
    header_new = (
        "帳單年月 繳款截止日 信用額度 帳單結帳日 循環信用利率 國內預借現金額度\n"
        "115/04 115/04/24 200,000 115/04/08 3.80% 20,000"
    )
    reordered_text = _replace_page_texts(
        (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT), header_old, header_new
    )
    closing_date = extract_fubon_closing_date("\n".join(reordered_text))
    assert closing_date == date(2026, 4, 8)
    assert closing_date != date(2026, 4, 24)


def test_supported_summary_fields_can_be_absent_without_review() -> None:
    cases: tuple[tuple[str, BankParser, tuple[str, ...], str, str], ...] = (
        (
            "cathay-minimum-missing",
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "min_payment",
            "本期最低應繳總額 2,715",
        ),
        (
            "cathay-closing-date-missing",
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "closing_date",
            "帳單結帳日 108/05/15",
        ),
        (
            "ctbc-closing-date-missing",
            CtbcV1Parser(),
            (CTBC_FIRST_PAGE_TEXT,),
            "closing_date",
            "帳單結帳日：2026/03/25",
        ),
        (
            "esun-minimum-missing",
            EsunV1Parser(),
            (ESUN_REAL_PAGE0_TEXT, ESUN_REAL_PAGE1_TEXT, ESUN_REAL_PAGE2_TEXT),
            "min_payment",
            "本期最低應繳金額",
        ),
        (
            "fubon-closing-date-missing",
            FubonV1Parser(),
            (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT),
            "closing_date",
            "帳單結帳日",
        ),
        (
            "sinopac-minimum-missing",
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            "min_payment",
            "本期最低應繳金額",
        ),
        (
            "sinopac-closing-date-missing",
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            "closing_date",
            "您的結帳日",
        ),
        (
            "taishin-minimum-missing",
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "min_payment",
            "本期最低應繳金額 5,234",
        ),
        (
            "taishin-closing-date-missing",
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "closing_date",
            "帳單結帳日 109/01/12",
        ),
    )
    for label, parser, page_texts, field, text_label in cases:
        baseline = _parse_with_texts(parser, page_texts)
        without_field = _replace_page_texts(
            page_texts, text_label, "unsupported summary value"
        )
        result = _parse_with_texts(parser, without_field)
        assert getattr(result, field) is None, f"case {label!r}: {field}"
        assert result.needs_review == baseline.needs_review, f"case {label!r}"
        assert result.parse_confidence == baseline.parse_confidence, f"case {label!r}"


def test_malformed_minimum_amount_is_null_and_does_not_fail_parse() -> None:
    cases: tuple[tuple[str, BankParser, tuple[str, ...], str, str], ...] = (
        (
            "cathay-comma-is-not-an-amount",
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "本期最低應繳總額 2,715",
            "本期最低應繳總額 ,",
        ),
        (
            "esun-comma-is-not-an-amount",
            EsunV1Parser(),
            (ESUN_REAL_PAGE0_TEXT, ESUN_REAL_PAGE1_TEXT, ESUN_REAL_PAGE2_TEXT),
            "TWD 0 26,920 26,920 2,692",
            "TWD 0 26,920 26,920 ,",
        ),
        (
            "sinopac-comma-is-not-an-amount",
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            "臺幣 7,147 7,147 12,579 0 0 99 12,579 1,311",
            "臺幣 7,147 7,147 12,579 0 0 99 12,579 ,",
        ),
        (
            "taishin-comma-is-not-an-amount",
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "本期最低應繳金額 5,234",
            "本期最低應繳金額 ,",
        ),
    )
    for label, parser, page_texts, old, new in cases:
        result = _parse_with_texts(parser, _replace_page_texts(page_texts, old, new))
        assert result.min_payment is None, f"case {label!r}"
        assert result.needs_review is False, f"case {label!r}"
        assert result.parse_confidence == 1.0, f"case {label!r}"


def test_labelled_metadata_does_not_take_values_from_next_line() -> None:
    cases: tuple[tuple[str, BankParser, tuple[str, ...], str, str, str], ...] = (
        (
            "cathay-amount-does-not-cross-newline",
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "本期最低應繳總額 2,715",
            "本期最低應繳總額\n130,000 信用額度",
            "min_payment",
        ),
        (
            "taishin-amount-does-not-cross-newline",
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "本期最低應繳金額 5,234",
            "本期最低應繳金額\n2026年 3月",
            "min_payment",
        ),
        (
            "cathay-date-does-not-cross-newline",
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "帳單結帳日 108/05/15",
            "帳單結帳日\n108/05/15",
            "closing_date",
        ),
        (
            "ctbc-date-does-not-cross-newline",
            CtbcV1Parser(),
            (CTBC_FIRST_PAGE_TEXT,),
            "帳單結帳日：2026/03/25",
            "帳單結帳日\n2026/03/25",
            "closing_date",
        ),
        (
            "sinopac-date-does-not-cross-newline",
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            "您的結帳日2026/03/12",
            "您的結帳日\n2026/03/12",
            "closing_date",
        ),
        (
            "taishin-date-does-not-cross-newline",
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "帳單結帳日 109/01/12",
            "帳單結帳日\n109/01/12",
            "closing_date",
        ),
    )
    for label, parser, page_texts, old, new, field in cases:
        result = _parse_with_texts(parser, _replace_page_texts(page_texts, old, new))
        assert getattr(result, field) is None, f"case {label!r}: {field}"
        assert result.needs_review is False, f"case {label!r}"
        assert result.parse_confidence == 1.0, f"case {label!r}"


def test_esun_minimum_payment_summary_row_edge_cases() -> None:
    complete_pages = (
        ESUN_REAL_PAGE0_TEXT,
        _replace_page_texts(
            (ESUN_REAL_PAGE1_TEXT,),
            "TWD 0 26,920 26,920 2,692",
            "TWD -1,234 2,345 1,111 111",
        )[0],
        ESUN_REAL_PAGE2_TEXT.replace("26,920", "1,111"),
    )
    complete = _parse_with_texts(EsunV1Parser(), complete_pages)
    assert complete.min_payment == 111
    assert complete.total_amount == 1111

    short_pages = (
        ESUN_REAL_PAGE0_TEXT,
        _replace_page_texts(
            (ESUN_REAL_PAGE1_TEXT,),
            "TWD 0 26,920 26,920 2,692",
            "TWD 1,000 2,345 1,111",
        )[0],
        ESUN_REAL_PAGE2_TEXT,
    )
    short = _parse_with_texts(EsunV1Parser(), short_pages)
    assert short.min_payment is None


def test_labeled_closing_date_accepts_fixture_supported_year_formats() -> None:
    cases: tuple[tuple[str, BankParser, tuple[str, ...], str, str, date], ...] = (
        (
            "cathay-gregorian-labeled-date",
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "108/05/15",
            "2019/05/15",
            date(2019, 5, 15),
        ),
        (
            "ctbc-roc-labeled-date",
            CtbcV1Parser(),
            (CTBC_FIRST_PAGE_TEXT,),
            "2026/03/25",
            "115/03/25",
            date(2026, 3, 25),
        ),
        (
            "fubon-gregorian-tabular-date",
            FubonV1Parser(),
            (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT),
            "115/04/08",
            "2026/04/08",
            date(2026, 4, 8),
        ),
        (
            "taishin-gregorian-labeled-date",
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "109/01/12",
            "2020/01/12",
            date(2020, 1, 12),
        ),
    )
    for label, parser, page_texts, old, new, expected in cases:
        result = _parse_with_texts(parser, _replace_page_texts(page_texts, old, new))
        assert result.closing_date == expected, f"case {label!r}"
