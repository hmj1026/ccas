"""Fixture-backed coverage for optional Bill summary metadata extraction."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
from ccas.parser.banks.esun_v1 import EsunV1Parser
from ccas.parser.banks.fubon_v1 import FubonV1Parser
from ccas.parser.banks.sinopac_v1 import SinopacV1Parser
from ccas.parser.banks.taishin_v1 import TaishinV1Parser
from ccas.parser.banks.ubot_v1 import UbotV1Parser
from ccas.parser.base import BankParser
from ccas.parser.result import ParseResult

from .conftest import (
    CATHAY_REAL_OLD_TEXT,
    CTBC_FIRST_PAGE_TEXT,
    ESUN_REAL_PAGE0_TEXT,
    ESUN_REAL_PAGE1_TEXT,
    ESUN_REAL_PAGE2_TEXT,
    FUBON_REAL_PAGE1_TEXT,
    FUBON_REAL_PAGE2_TEXT,
    SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT,
    SINOPAC_REAL_TXN_PAGE_TEXT,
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
            None,
            date(2026, 1, 27),
            id="ubot-roc-interest-rate-row",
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
