from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.banks.esun_v1 import EsunV1Parser
from ccas.parser.banks.sinopac_v1 import SinopacV1Parser
from ccas.parser.banks.taishin_v1 import TaishinV1Parser
from ccas.parser.base import BankParser
from ccas.parser.result import ParseResult, finalize_parse_result

from .conftest import (
    CATHAY_REAL_NEW_TEXT,
    CATHAY_SHORT_DATE_TRANSACTIONS_TEXT,
    ESUN_REAL_PAGE0_TEXT,
    ESUN_REAL_PAGE1_TEXT,
    ESUN_REAL_PAGE2_TEXT,
    SINOPAC_REAL_FIRST_PAGE_TEXT,
    SINOPAC_REAL_TXN_PAGE_TEXT,
    TAISHIN_REAL_SUMMARY_TEXT,
    TAISHIN_REAL_TRANSACTIONS_TEXT,
    make_mock_page,
)

_PAYMENT_MERCHANTS = {
    "CATHAY": "本行自動扣繳",
    "ESUN": "感謝您辦理本行自動轉帳繳款！",
    "TAISHIN": "您的付款已收到，謝謝您！",
    "SINOPAC": "永豐自扣已入帳，謝謝！",
}


def _replace_once(text: str, old: str, new: str) -> str:
    assert old in text
    return text.replace(old, new, 1)


def _replace_page_once(
    pages: tuple[str, ...], page_index: int, old: str, new: str
) -> tuple[str, ...]:
    updated = list(pages)
    updated[page_index] = _replace_once(updated[page_index], old, new)
    return tuple(updated)


def _parse_fixture(
    parser_module: str, parser: BankParser, page_texts: tuple[str, ...]
) -> ParseResult:
    pdf = MagicMock()
    pdf.pages = [make_mock_page(text) for text in page_texts]
    with patch(f"{parser_module}.pdfplumber.open") as open_pdf:
        open_pdf.return_value.__enter__.return_value = pdf
        return parser.parse(Path("real-layout-payment-row-fixture.pdf"))


def _assert_payment_row_fixture_contract(
    *,
    parser_module: str,
    parser: BankParser,
    page_texts: tuple[str, ...],
    update_total: Callable[[tuple[str, ...], int], tuple[str, ...]],
    changed_purchase: tuple[int, str, str],
) -> None:
    initial = _parse_fixture(parser_module, parser, page_texts)
    payment_merchant = _PAYMENT_MERCHANTS[initial.bank_code]
    expected_total = sum(
        transaction.amount
        for transaction in initial.transactions
        if not (
            transaction.merchant.strip() == payment_merchant and transaction.amount < 0
        )
    )
    reconciled_pages = update_total(page_texts, expected_total)
    reconciled = _parse_fixture(parser_module, parser, reconciled_pages)

    assert any(
        transaction.merchant.strip() == payment_merchant and transaction.amount < 0
        for transaction in reconciled.transactions
    )
    assessed = finalize_parse_result(reconciled, method="rules")
    assert assessed.needs_review is False
    assert assessed.review_reasons == ()

    page_index, old_purchase, new_purchase = changed_purchase
    mismatched_pages = _replace_page_once(
        reconciled_pages, page_index, old_purchase, new_purchase
    )
    mismatched = finalize_parse_result(
        _parse_fixture(parser_module, parser, mismatched_pages), method="rules"
    )
    assert mismatched.needs_review is True
    assert "交易明細加總與帳單總額不一致" in mismatched.review_reasons


def test_cathay_real_layout_payment_row_stays_stored_and_is_excluded_from_sum() -> None:
    page_texts = (CATHAY_REAL_NEW_TEXT, CATHAY_SHORT_DATE_TRANSACTIONS_TEXT)

    def update_total(pages: tuple[str, ...], amount: int) -> tuple[str, ...]:
        return _replace_page_once(
            pages,
            0,
            "本期應繳總額 1,067",
            f"本期應繳總額 {amount:,}",
        )

    _assert_payment_row_fixture_contract(
        parser_module="ccas.parser.banks.cathay_v1",
        parser=CathayV1Parser(),
        page_texts=page_texts,
        update_total=update_total,
        changed_purchase=(
            1,
            "某某ＯＵＴＬＥＴ（餐廳 2,350",
            "某某ＯＵＴＬＥＴ（餐廳 2,351",
        ),
    )


def test_esun_real_layout_payment_row_stays_stored_and_is_excluded_from_sum() -> None:
    page_texts = (ESUN_REAL_PAGE0_TEXT, ESUN_REAL_PAGE1_TEXT, ESUN_REAL_PAGE2_TEXT)

    def update_total(pages: tuple[str, ...], amount: int) -> tuple[str, ...]:
        return _replace_page_once(
            pages,
            2,
            "本期應繳總金額： TWD 26,920",
            f"本期應繳總金額： TWD {amount:,}",
        )

    _assert_payment_row_fixture_contract(
        parser_module="ccas.parser.banks.esun_v1",
        parser=EsunV1Parser(),
        page_texts=page_texts,
        update_total=update_total,
        changed_purchase=(
            1,
            "連加＊連加＊某百貨分店 TWD 142",
            "連加＊連加＊某百貨分店 TWD 143",
        ),
    )


def test_taishin_fixture_payment_row_is_stored_and_excluded_from_sum() -> None:
    page_texts = (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT)

    def update_total(pages: tuple[str, ...], amount: int) -> tuple[str, ...]:
        return _replace_page_once(
            pages,
            0,
            "=本期累計應繳金額 35,366",
            f"=本期累計應繳金額 {amount:,}",
        )

    _assert_payment_row_fixture_contract(
        parser_module="ccas.parser.banks.taishin_v1",
        parser=TaishinV1Parser(),
        page_texts=page_texts,
        update_total=update_total,
        changed_purchase=(
            1,
            "ＰＣＨＯＭＥ１ 第 14/30 期 993",
            "ＰＣＨＯＭＥ１ 第 14/30 期 994",
        ),
    )


def test_sinopac_fixture_payment_row_is_stored_and_excluded_from_sum() -> None:
    page_texts = (SINOPAC_REAL_FIRST_PAGE_TEXT, SINOPAC_REAL_TXN_PAGE_TEXT)

    def update_total(pages: tuple[str, ...], amount: int) -> tuple[str, ...]:
        updated = _replace_page_once(
            pages,
            0,
            "臺幣 7,147 7,147 12,579 0 0 12,579 1,311",
            f"臺幣 7,147 7,147 12,579 0 0 {amount:,} 1,311",
        )
        return _replace_page_once(
            updated,
            1,
            "您的正卡，本期應繳金額合計 12,579",
            f"您的正卡，本期應繳金額合計 {amount:,}",
        )

    _assert_payment_row_fixture_contract(
        parser_module="ccas.parser.banks.sinopac_v1",
        parser=SinopacV1Parser(),
        page_texts=page_texts,
        update_total=update_total,
        changed_purchase=(
            1,
            "悠遊卡自動加值─台北捷 500",
            "悠遊卡自動加值─台北捷 501",
        ),
    )
