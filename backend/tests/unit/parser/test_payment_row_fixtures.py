from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.banks.esun_v1 import EsunV1Parser
from ccas.parser.banks.fubon_v1 import FubonV1Parser
from ccas.parser.banks.sinopac_v1 import SinopacV1Parser
from ccas.parser.banks.taishin_v1 import TaishinV1Parser
from ccas.parser.base import BankParser
from ccas.parser.result import ParseResult, assess_parse_result
from ccas.shared.payment_rows import TransactionKind, classify_transaction

from .conftest import (
    CATHAY_REAL_NEW_TEXT,
    CATHAY_SHORT_DATE_TRANSACTIONS_TEXT,
    ESUN_REAL_PAGE0_TEXT,
    ESUN_REAL_PAGE1_TEXT,
    ESUN_REAL_PAGE2_TEXT,
    FUBON_REAL_PAGE1_TEXT,
    FUBON_REAL_PAGE2_TEXT,
    SINOPAC_REAL_FIRST_PAGE_TEXT,
    SINOPAC_REAL_TXN_PAGE_TEXT,
    TAISHIN_REAL_SUMMARY_TEXT,
    TAISHIN_REAL_TRANSACTIONS_TEXT,
    make_mock_page,
    make_statement_pages,
)


def _replace_once(text: str, old: str, new: str) -> str:
    assert old in text
    return text.replace(old, new, 1)


def _replace_page_once(
    pages: tuple[str, ...], page_index: int, old: str, new: str
) -> tuple[str, ...]:
    updated = list(pages)
    updated[page_index] = _replace_once(updated[page_index], old, new)
    return tuple(updated)


def _parse_fixture(parser: BankParser, page_texts: tuple[str, ...]) -> ParseResult:
    pages = make_statement_pages(*(make_mock_page(text) for text in page_texts))
    return parser.parse(pages)


def _assert_payment_row_fixture_contract(
    *,
    parser: BankParser,
    page_texts: tuple[str, ...],
    update_total: Callable[[tuple[str, ...], int], tuple[str, ...]],
    changed_purchase: tuple[int, str, str],
) -> None:
    initial = _parse_fixture(parser, page_texts)
    expected_total = sum(
        transaction.amount
        for transaction in initial.transactions
        if classify_transaction(
            initial.bank_code, transaction.merchant, transaction.amount
        )
        is TransactionKind.SPENDING
    )
    reconciled_pages = update_total(page_texts, expected_total)
    reconciled = _parse_fixture(parser, reconciled_pages)

    assert any(
        classify_transaction(
            reconciled.bank_code, transaction.merchant, transaction.amount
        )
        is TransactionKind.PAYMENT
        for transaction in reconciled.transactions
    )
    assessed = assess_parse_result(
        replace(reconciled, statement_balance=None), method="ocr"
    ).result
    assert assessed.needs_review is False
    assert assessed.review_reasons == ()

    page_index, old_purchase, new_purchase = changed_purchase
    mismatched_pages = _replace_page_once(
        reconciled_pages, page_index, old_purchase, new_purchase
    )
    mismatched = assess_parse_result(
        replace(_parse_fixture(parser, mismatched_pages), statement_balance=None),
        method="ocr",
    ).result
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
        parser=SinopacV1Parser(),
        page_texts=page_texts,
        update_total=update_total,
        changed_purchase=(
            1,
            "悠遊卡自動加值─台北捷 500",
            "悠遊卡自動加值─台北捷 501",
        ),
    )


def test_fubon_real_layout_payment_row_is_stored_and_excluded_from_sum() -> None:
    page_texts = (FUBON_REAL_PAGE1_TEXT, FUBON_REAL_PAGE2_TEXT)

    def update_total(pages: tuple[str, ...], amount: int) -> tuple[str, ...]:
        return _replace_page_once(
            pages,
            0,
            "本期應繳總額 11,274元",
            f"本期應繳總額 {amount:,}元",
        )

    _assert_payment_row_fixture_contract(
        parser=FubonV1Parser(),
        page_texts=page_texts,
        update_total=update_total,
        changed_purchase=(
            0,
            "115/03/08 好市多台中店 115/03/09 TWD 3,098",
            "115/03/08 好市多台中店 115/03/09 TWD 3,099",
        ),
    )
