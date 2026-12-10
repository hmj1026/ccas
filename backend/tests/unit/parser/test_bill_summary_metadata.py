"""Fixture-backed coverage for optional Bill summary metadata extraction."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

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
)


def _parse_with_texts(
    parser: BankParser,
    page_texts: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> ParseResult:
    mock_pdf = MagicMock()
    mock_pdf.pages = [make_mock_page(text) for text in page_texts]
    mock_pdf.__enter__ = MagicMock(return_value=mock_pdf)
    mock_pdf.__exit__ = MagicMock(return_value=False)

    def open_pdf(_path: Path) -> MagicMock:
        return mock_pdf

    monkeypatch.setattr("pdfplumber.open", open_pdf)
    return parser.parse(Path("synthetic-statement.pdf"))


def _replace_page_texts(
    page_texts: tuple[str, ...], old: str, new: str
) -> tuple[str, ...]:
    replaced = tuple(
        text.replace(old, new, 1) if old in text else text for text in page_texts
    )
    if replaced == page_texts:
        raise AssertionError(f"fixture text not found: {old!r}")
    return replaced


@pytest.mark.parametrize(
    ("parser", "page_texts", "min_payment", "closing_date"),
    [
        pytest.param(
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            2715,
            date(2019, 5, 15),
            id="cathay-roc-summary",
        ),
        pytest.param(
            CtbcV1Parser(),
            (CTBC_FIRST_PAGE_TEXT,),
            None,
            date(2026, 3, 25),
            id="ctbc-labeled-gregorian-close-date",
        ),
        pytest.param(
            EsunV1Parser(),
            (ESUN_REAL_PAGE0_TEXT, ESUN_REAL_PAGE1_TEXT, ESUN_REAL_PAGE2_TEXT),
            2692,
            None,
            id="esun-minimum-without-labeled-close-date",
        ),
        pytest.param(
            FubonV1Parser(),
            (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT),
            None,
            date(2026, 4, 8),
            id="fubon-roc-table-close-date",
        ),
        pytest.param(
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            1311,
            date(2026, 3, 12),
            id="sinopac-gregorian-summary",
        ),
        pytest.param(
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            5234,
            date(2020, 1, 12),
            id="taishin-roc-summary",
        ),
        pytest.param(
            UbotV1Parser(),
            (UBOT_REAL_SUMMARY_TEXT, UBOT_REAL_TRANSACTIONS_TEXT),
            6850,
            date(2026, 1, 27),
            id="ubot-interest-rate-row-closing-date",
        ),
    ],
)
def test_parsers_extract_only_fixture_supported_summary_metadata(
    parser: BankParser,
    page_texts: tuple[str, ...],
    min_payment: int | None,
    closing_date: date | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _parse_with_texts(parser, page_texts, monkeypatch)

    assert result.min_payment == min_payment
    assert result.closing_date == closing_date
    assert result.needs_review is False
    assert result.parse_confidence == 1.0


def test_cathay_grid_two_date_row_extracts_closing_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _parse_with_texts(CathayV1Parser(), (CATHAY_REAL_GRID_TEXT,), monkeypatch)

    assert result.closing_date == date(2023, 3, 15)
    assert result.needs_review is False
    assert result.parse_confidence == 1.0


def test_cathay_short_date_payment_slip_reads_minimum_before_label() -> None:
    assert extract_cathay_min_payment(CATHAY_SHORT_DATE_PAYMENT_SLIP_TEXT) == 1250
    assert extract_cathay_closing_date(CATHAY_SHORT_DATE_PAYMENT_SLIP_TEXT) is None


def test_cathay_min_payment_preserves_existing_same_line_formats() -> None:
    assert extract_cathay_min_payment(CATHAY_REAL_OLD_TEXT) == 2715
    assert extract_cathay_min_payment("本期最低應繳金額 NT 2,715") == 2715


@pytest.mark.parametrize(
    ("parser", "page_texts", "field", "label"),
    [
        pytest.param(
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "min_payment",
            "本期最低應繳總額 2,715",
            id="cathay-minimum-missing",
        ),
        pytest.param(
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "closing_date",
            "帳單結帳日 108/05/15",
            id="cathay-closing-date-missing",
        ),
        pytest.param(
            CtbcV1Parser(),
            (CTBC_FIRST_PAGE_TEXT,),
            "closing_date",
            "帳單結帳日：2026/03/25",
            id="ctbc-closing-date-missing",
        ),
        pytest.param(
            EsunV1Parser(),
            (ESUN_REAL_PAGE0_TEXT, ESUN_REAL_PAGE1_TEXT, ESUN_REAL_PAGE2_TEXT),
            "min_payment",
            "本期最低應繳金額",
            id="esun-minimum-missing",
        ),
        pytest.param(
            FubonV1Parser(),
            (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT),
            "closing_date",
            "帳單結帳日",
            id="fubon-closing-date-missing",
        ),
        pytest.param(
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            "min_payment",
            "本期最低應繳金額",
            id="sinopac-minimum-missing",
        ),
        pytest.param(
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            "closing_date",
            "您的結帳日",
            id="sinopac-closing-date-missing",
        ),
        pytest.param(
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "min_payment",
            "本期最低應繳金額 5,234",
            id="taishin-minimum-missing",
        ),
        pytest.param(
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "closing_date",
            "帳單結帳日 109/01/12",
            id="taishin-closing-date-missing",
        ),
    ],
)
def test_supported_summary_fields_can_be_absent_without_review(
    parser: BankParser,
    page_texts: tuple[str, ...],
    field: str,
    label: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = _parse_with_texts(parser, page_texts, monkeypatch)
    without_field = _replace_page_texts(page_texts, label, "unsupported summary value")
    result = _parse_with_texts(parser, without_field, monkeypatch)

    assert getattr(result, field) is None
    assert result.needs_review == baseline.needs_review
    assert result.parse_confidence == baseline.parse_confidence


@pytest.mark.parametrize(
    ("parser", "page_texts", "old", "new"),
    [
        pytest.param(
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "本期最低應繳總額 2,715",
            "本期最低應繳總額 ,",
            id="cathay-comma-is-not-an-amount",
        ),
        pytest.param(
            EsunV1Parser(),
            (ESUN_REAL_PAGE0_TEXT, ESUN_REAL_PAGE1_TEXT, ESUN_REAL_PAGE2_TEXT),
            "TWD 0 26,920 26,920 2,692",
            "TWD 0 26,920 26,920 ,",
            id="esun-comma-is-not-an-amount",
        ),
        pytest.param(
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            "臺幣 7,147 7,147 12,579 0 0 99 12,579 1,311",
            "臺幣 7,147 7,147 12,579 0 0 99 12,579 ,",
            id="sinopac-comma-is-not-an-amount",
        ),
        pytest.param(
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "本期最低應繳金額 5,234",
            "本期最低應繳金額 ,",
            id="taishin-comma-is-not-an-amount",
        ),
    ],
)
def test_malformed_minimum_amount_is_null_and_does_not_fail_parse(
    parser: BankParser,
    page_texts: tuple[str, ...],
    old: str,
    new: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _parse_with_texts(
        parser, _replace_page_texts(page_texts, old, new), monkeypatch
    )

    assert result.min_payment is None
    assert result.needs_review is False
    assert result.parse_confidence == 1.0


@pytest.mark.parametrize(
    ("parser", "page_texts", "old", "new", "field"),
    [
        pytest.param(
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "本期最低應繳總額 2,715",
            "本期最低應繳總額\n130,000 信用額度",
            "min_payment",
            id="cathay-amount-does-not-cross-newline",
        ),
        pytest.param(
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "本期最低應繳金額 5,234",
            "本期最低應繳金額\n2026年 3月",
            "min_payment",
            id="taishin-amount-does-not-cross-newline",
        ),
        pytest.param(
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "帳單結帳日 108/05/15",
            "帳單結帳日\n108/05/15",
            "closing_date",
            id="cathay-date-does-not-cross-newline",
        ),
        pytest.param(
            CtbcV1Parser(),
            (CTBC_FIRST_PAGE_TEXT,),
            "帳單結帳日：2026/03/25",
            "帳單結帳日\n2026/03/25",
            "closing_date",
            id="ctbc-date-does-not-cross-newline",
        ),
        pytest.param(
            SinopacV1Parser(),
            (SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT),
            "您的結帳日2026/03/12",
            "您的結帳日\n2026/03/12",
            "closing_date",
            id="sinopac-date-does-not-cross-newline",
        ),
        pytest.param(
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "帳單結帳日 109/01/12",
            "帳單結帳日\n109/01/12",
            "closing_date",
            id="taishin-date-does-not-cross-newline",
        ),
    ],
)
def test_labelled_metadata_does_not_take_values_from_next_line(
    parser: BankParser,
    page_texts: tuple[str, ...],
    old: str,
    new: str,
    field: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _parse_with_texts(
        parser, _replace_page_texts(page_texts, old, new), monkeypatch
    )

    assert getattr(result, field) is None
    assert result.needs_review is False
    assert result.parse_confidence == 1.0


def test_esun_minimum_uses_last_amount_from_a_complete_summary_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page_texts = (
        ESUN_REAL_PAGE0_TEXT,
        _replace_page_texts(
            (ESUN_REAL_PAGE1_TEXT,),
            "TWD 0 26,920 26,920 2,692",
            "TWD -1,234 2,345 1,111 111",
        )[0],
        ESUN_REAL_PAGE2_TEXT.replace("26,920", "1,111"),
    )

    result = _parse_with_texts(EsunV1Parser(), page_texts, monkeypatch)

    assert result.min_payment == 111
    assert result.total_amount == 1111


def test_esun_three_amount_row_does_not_produce_minimum_payment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page_texts = (
        ESUN_REAL_PAGE0_TEXT,
        _replace_page_texts(
            (ESUN_REAL_PAGE1_TEXT,),
            "TWD 0 26,920 26,920 2,692",
            "TWD 1,000 2,345 1,111",
        )[0],
        ESUN_REAL_PAGE2_TEXT,
    )

    result = _parse_with_texts(EsunV1Parser(), page_texts, monkeypatch)

    assert result.min_payment is None


def test_sinopac_zero_balance_fixture_keeps_labeled_closing_date() -> None:
    assert extract_sinopac_closing_date(SINOPAC_ZERO_BALANCE_FIRST_PAGE_TEXT) == date(
        2021, 5, 12
    )


@pytest.mark.parametrize(
    ("parser", "page_texts", "old", "new", "expected"),
    [
        pytest.param(
            CathayV1Parser(),
            (CATHAY_REAL_OLD_TEXT,),
            "108/05/15",
            "2019/05/15",
            date(2019, 5, 15),
            id="cathay-gregorian-labeled-date",
        ),
        pytest.param(
            CtbcV1Parser(),
            (CTBC_FIRST_PAGE_TEXT,),
            "2026/03/25",
            "115/03/25",
            date(2026, 3, 25),
            id="ctbc-roc-labeled-date",
        ),
        pytest.param(
            FubonV1Parser(),
            (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT),
            "115/04/08",
            "2026/04/08",
            date(2026, 4, 8),
            id="fubon-gregorian-tabular-date",
        ),
        pytest.param(
            TaishinV1Parser(),
            (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT),
            "109/01/12",
            "2020/01/12",
            date(2020, 1, 12),
            id="taishin-gregorian-labeled-date",
        ),
    ],
)
def test_labeled_closing_date_accepts_fixture_supported_year_formats(
    parser: BankParser,
    page_texts: tuple[str, ...],
    old: str,
    new: str,
    expected: date,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _parse_with_texts(
        parser, _replace_page_texts(page_texts, old, new), monkeypatch
    )

    assert result.closing_date == expected


def test_fubon_reordered_header_maps_closing_date_by_column() -> None:
    header_old = (
        "帳單年月 信用額度 國內預借現金額度 帳單結帳日 繳款截止日 循環信用利率\n"
        "115/04 200,000 20,000 115/04/08 115/04/24 3.80%"
    )
    header_new = (
        "帳單年月 繳款截止日 信用額度 帳單結帳日 循環信用利率 國內預借現金額度\n"
        "115/04 115/04/24 200,000 115/04/08 3.80% 20,000"
    )
    text = _replace_page_texts(
        (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT), header_old, header_new
    )

    closing_date = extract_fubon_closing_date("\n".join(text))
    assert closing_date == date(2026, 4, 8)
    assert closing_date != date(2026, 4, 24)
