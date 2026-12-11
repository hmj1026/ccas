from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pytest

from ccas.parser.banks.cathay_v1 import CathayV1Parser
from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
from ccas.parser.banks.esun_v1 import EsunV1Parser
from ccas.parser.banks.fubon_v1 import FubonV1Parser
from ccas.parser.banks.sinopac_v1 import SinopacV1Parser
from ccas.parser.banks.taishin_v1 import TaishinV1Parser
from ccas.parser.banks.ubot_v1 import UbotV1Parser
from ccas.parser.pages import StatementPage, StatementPages
from ccas.parser.result import StatementBalance


def _parse_text(parser: object, text: str):
    page = MagicMock(spec_set=StatementPage)
    page.text.return_value = text
    page.tables.return_value = []
    page.words.return_value = []
    page.search.return_value = []
    page.images = []
    page.bbox = (0.0, 0.0, 595.0, 842.0)
    pages = StatementPages((page,), f"{getattr(parser, 'bank_code')}-synthetic.pdf")
    return getattr(parser, "parse")(pages)


_COMMON = {
    "TAISHIN": (
        TaishinV1Parser,
        "台新銀行 信用卡帳單\n2026年03月份帳單\n繳款截止日 2026/04/15\n"
        "本期應繳總額 300\n",
    ),
    "CATHAY": (
        CathayV1Parser,
        "國泰世華 信用卡\n帳單月份：2026年03月\n繳費截止日：2026/04/15\n"
        "本期應繳總額：NT$ 153\n",
    ),
    "SINOPAC": (
        SinopacV1Parser,
        "永豐銀行 信用卡\n2026年03月份帳單\n繳費截止日：2026/04/15\n"
        "本期應繳總額：NT$ 153\n",
    ),
    "CTBC": (
        CtbcV1Parser,
        "中國信託 信用卡\n帳單月份：2026年03月\n繳費截止日：2026/04/15\n"
        "本期應繳總額：NT$ 153\n",
    ),
    "FUBON": (
        FubonV1Parser,
        "台北富邦 信用卡\n帳單月份：2026年03月\n繳費截止日：2026/04/15\n"
        "本期應繳總額：NT$ 153\n",
    ),
    "ESUN": (
        EsunV1Parser,
        "玉山 信用卡帳單\n2026年03月份帳單\n繳費截止日：2026/04/15\n"
        "本期應繳總金額：TWD 153\n",
    ),
    "UBOT": (
        UbotV1Parser,
        "聯邦銀行 信用卡\n2026年03月份帳單\n繳費截止日：2026/04/15\n"
        "本期應繳總額：NT$ 60\n",
    ),
}

_DUPLICATE_SUMMARY_ROWS = {
    "TAISHIN": (
        "上期應繳總額 1,000\n-已繳退款總額 1,200\n"
        "+本期新增款項 500\n=本期累計應繳金額 300\n",
        "上期應繳總額 1,000\n-已繳退款總額 1,200\n"
        "+本期新增款項 501\n=本期累計應繳金額 301\n",
        StatementBalance(-200, 500, 0, 1200),
    ),
    "CATHAY": (
        "新臺幣TWD 100 20 70 1 2 0 153\n",
        "新臺幣TWD 100 20 71 1 2 0 154\n",
        StatementBalance(80, 70, 3, 20),
    ),
    "SINOPAC": (
        "臺幣 100 20 73 1 2 153 40\n",
        "臺幣 100 20 74 1 2 154 40\n",
        StatementBalance(80, 73, 3, 20),
    ),
    "CTBC": (
        "115/03/10 100 72 2 20 1 +153\n",
        "115/03/10 100 73 2 20 1 +154\n",
        StatementBalance(80, 71, 2, None),
    ),
    "FUBON": (
        "前期應繳總額 - 繳(退)金額 調整 本期新增 本期應繳總額 最低應繳 循環本金\n"
        "100 20 1 74 153 40 0\n",
        "前期應繳總額 - 繳(退)金額 調整 本期新增 本期應繳總額 最低應繳 循環本金\n"
        "100 20 1 75 154 40 0\n",
        StatementBalance(80, 73, 0, None),
    ),
    "ESUN": (
        "TWD 80 73 153 40\n",
        "TWD 80 74 154 40\n",
        StatementBalance(80, 73, 0, None),
    ),
    "UBOT": (
        "上期金額 100\n",
        "上期金額 101\n",
        StatementBalance(100, None),
    ),
}


@pytest.mark.parametrize(
    ("bank", "summary_row", "expected"),
    [
        (
            "TAISHIN",
            "上期應繳總額 1,000\n-已繳退款總額 1,200\n"
            "+本期新增款項 500\n=本期累計應繳金額 300\n",
            StatementBalance(-200, 500, 0, 1200),
        ),
        (
            "CATHAY",
            "新臺幣TWD 100 20 70 1 2 0 153\n",
            StatementBalance(80, 70, 3, 20),
        ),
        (
            "CATHAY",
            "新臺幣\n100 20 70 1 2 0 153 40\n",
            StatementBalance(80, 70, 3, 20),
        ),
        (
            "SINOPAC",
            "臺幣 100 20 73 1 2 153 40\n",
            StatementBalance(80, 73, 3, 20),
        ),
        (
            "CTBC",
            "115/03/10 100 72 2 20 1 +153\n",
            StatementBalance(80, 71, 2, None),
        ),
        (
            "FUBON",
            "前期應繳總額 - 繳(退)金額 調整 本期新增 本期應繳總額 最低應繳 循環本金\n"
            "100 20 1 74 153 40 0\n",
            StatementBalance(80, 73, 0, None),
        ),
        (
            "ESUN",
            "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額\n"
            "TWD 80 73 153 40\n",
            StatementBalance(80, 73, 0, None),
        ),
    ],
)
def test_bank_parser_extracts_statement_balance(
    bank: str, summary_row: str, expected: StatementBalance
) -> None:
    parser_type, common_text = _COMMON[bank]

    result = _parse_text(parser_type(), common_text + summary_row)

    assert result.statement_balance == expected
    assert result.billing_month == "2026-03"
    assert result.due_date == date(2026, 4, 15)


@pytest.mark.parametrize(
    ("payments", "expected_carried"),
    [
        ("", 100),
        ("上期付款金額已收到，謝謝！ -20\n", 80),
        (
            "上期付款金額已收到，謝謝！ -10\n上期付款金額已收到，謝謝！ -20\n",
            70,
        ),
    ],
)
def test_ubot_extracts_zero_one_or_multiple_received_payment_lines(
    payments: str, expected_carried: int
) -> None:
    parser_type, common_text = _COMMON["UBOT"]
    text = common_text.replace("NT$ 60", "NT$ 100")
    text += f"上期金額 100\n{payments}"

    result = _parse_text(parser_type(), text)

    assert result.statement_balance == StatementBalance(expected_carried, None)


def test_ubot_payment_line_date_can_precede_received_amount() -> None:
    parser_type, common_text = _COMMON["UBOT"]
    text = common_text.replace("NT$ 60", "NT$ 80")
    text += "上期金額 100\n上期付款金額已收到 113/05/10 -20\n"

    result = _parse_text(parser_type(), text)

    assert result.statement_balance == StatementBalance(80, None)


def test_ubot_received_payment_without_amount_invalidates_statement_balance(
    caplog: pytest.LogCaptureFixture,
) -> None:
    parser_type, common_text = _COMMON["UBOT"]
    text = common_text.replace("NT$ 60", "NT$ 100")
    text += "上期金額 100\n上期付款金額已收到 113/05/10\n"

    result = _parse_text(parser_type(), text)

    assert result.statement_balance is None
    assert "UBOT 2026-03" in caplog.text
    assert "無法解析" in caplog.text


@pytest.mark.parametrize("bank", tuple(_COMMON))
def test_different_duplicate_bank_summary_rows_are_rejected(
    bank: str, caplog: pytest.LogCaptureFixture
) -> None:
    parser_type, common_text = _COMMON[bank]
    first, second, _expected = _DUPLICATE_SUMMARY_ROWS[bank]

    result = _parse_text(parser_type(), common_text + first + second)

    assert result.statement_balance is None
    assert f"{bank} 2026-03 摘要列出現 2 筆" in caplog.text


@pytest.mark.parametrize("bank", tuple(_COMMON))
def test_identical_duplicate_bank_summary_rows_keep_balance(bank: str) -> None:
    parser_type, common_text = _COMMON[bank]
    first, _different, expected = _DUPLICATE_SUMMARY_ROWS[bank]

    result = _parse_text(parser_type(), common_text + first + first)

    assert result.statement_balance == expected


def test_fubon_summary_supports_negative_adjustment_and_new_charges() -> None:
    parser_type, common_text = _COMMON["FUBON"]
    text = common_text + (
        "前期應繳總額 - 繳(退)金額 調整 本期新增 本期應繳總額 最低應繳 循環本金\n"
        "1,000 0 50 -700 250 25 0\n"
    )

    result = _parse_text(parser_type(), text)

    assert result.statement_balance == StatementBalance(1000, -750)


@pytest.mark.parametrize("bank", tuple(_COMMON))
def test_missing_bank_summary_row_logs_warning_and_leaves_balance_absent(
    bank: str, caplog: pytest.LogCaptureFixture
) -> None:
    parser_type, common_text = _COMMON[bank]

    result = _parse_text(parser_type(), common_text)

    assert result.statement_balance is None
    assert f"{bank} 2026-03 找不到摘要列" in caplog.text
