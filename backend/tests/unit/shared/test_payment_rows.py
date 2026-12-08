from __future__ import annotations

import pytest

from ccas.shared.payment_rows import is_payment_row

PAYMENT_ROWS = (
    ("CATHAY", "本行自動扣繳"),
    ("ESUN", "感謝您辦理本行自動轉帳繳款！"),
    ("TAISHIN", "您的付款已收到，謝謝您！"),
    ("SINOPAC", "永豐自扣已入帳，謝謝！"),
)


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_known_negative_payment_rows_are_recognized(
    bank_code: str, merchant: str
) -> None:
    assert is_payment_row(bank_code, merchant, -1) is True


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_payment_row_requires_the_matching_bank_code(
    bank_code: str, merchant: str
) -> None:
    assert is_payment_row("CTBC", merchant, -1) is False


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_positive_amount_is_not_a_payment_row(bank_code: str, merchant: str) -> None:
    assert is_payment_row(bank_code, merchant, 1) is False


@pytest.mark.parametrize(("bank_code", "merchant"), PAYMENT_ROWS)
def test_longer_merchant_text_is_not_a_payment_row(
    bank_code: str, merchant: str
) -> None:
    assert is_payment_row(bank_code, f"{merchant} 備註", -1) is False


def test_unknown_bank_and_unknown_payment_wording_are_not_payment_rows() -> None:
    assert is_payment_row("UNKNOWN", "本行自動扣繳", -1) is False
    assert is_payment_row("CATHAY", "本行自動扣款", -1) is False


def test_esun_wording_without_fullwidth_exclamation_is_not_a_payment_row() -> None:
    assert is_payment_row("ESUN", "感謝您辦理本行自動轉帳繳款", -1) is False


def test_surrounding_whitespace_is_trimmed_before_matching() -> None:
    assert is_payment_row("CATHAY", " \t本行自動扣繳\n", -1) is True
