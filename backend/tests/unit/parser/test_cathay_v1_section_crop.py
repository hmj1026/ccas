"""Public parser checks for Cathay's transaction section selection."""

from __future__ import annotations

from ccas.parser.banks.cathay_v1 import CathayV1Parser

from .conftest import make_mock_page, parse_fixture_transactions


def _transactions(text: str):
    return parse_fixture_transactions(
        CathayV1Parser(), [make_mock_page(text)], 2026, billing_month=3
    )


def test_parse_stops_at_installment_heading_section() -> None:
    text = (
        "消費明細\n"
        "2026/01/15 2026/01/15 星巴克 120\n"
        "2026/01/20 2026/01/20 全聯 500\n"
        "帳單分期資訊\n"
        "2026/01/21 2026/01/21 分期明細 33,293\n"
    )
    transactions = _transactions(text)
    assert [item.merchant for item in transactions] == ["星巴克", "全聯"]


def test_parse_stops_at_installment_details_after_rows() -> None:
    text = (
        "消費明細\n"
        "2026/01/15 2026/01/15 星巴克 120\n"
        "2026/01/20 2026/01/20 全聯 500\n"
        "◎ 台端本期帳單分期未到期本金總餘額合計為新臺幣22,192元，"
        "各分期產品未到期資訊如次：\n"
        "消費日 分期交易摘要 分期總金額 未到期本金 總費用年百分率 卡號後四碼\n"
        "113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n"
    )
    transactions = _transactions(text)
    assert [item.merchant for item in transactions] == ["星巴克", "全聯"]


def test_parse_keeps_installment_transaction_row_and_stops_at_summary() -> None:
    text = (
        "03/04 03/04 本行自動扣繳 -5,968\n"
        "12/09 03/14 帳單分期 04/12 2,774 TW TWD\n"
        "02/15 02/18 商店甲 156 1234 5678 TW TWD\n"
        "本期應繳總額 4,476\n"
        "◎ 台端本期帳單分期未到期本金總餘額合計為新臺幣22,192元，"
        "各分期產品未到期資訊如次：\n"
        "113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n"
    )
    transactions = _transactions(text)
    assert {item.merchant for item in transactions} >= {
        "本行自動扣繳",
        "帳單分期 04/12",
        "商店甲",
    }
    assert all("分期交易摘要" not in item.merchant for item in transactions)


def test_parse_stops_at_reward_sections() -> None:
    for anchor in ("紅利點數", "優惠回饋", "本期回饋", "累積紅利", "循環信用"):
        text = (
            "消費明細\n"
            "2026/01/15 2026/01/15 星巴克 120\n"
            f"{anchor}\n"
            "2026/01/16 2026/01/16 抽獎活動 100\n"
        )
        transactions = _transactions(text)
        assert [item.merchant for item in transactions] == ["星巴克"]


def test_parse_ignores_reward_anchor_before_transaction_table() -> None:
    text = (
        "紅利點數 0 0 0 0 0\n"
        "上期帳單總額 2,192\n"
        "05/01 05/02 國泰世華網路轉帳繳款 -2,192\n"
        "04/28 04/29 好市多台中店 2,207 3049 TW TWD\n"
        "◎台端本期帳單分期未到期本金總餘額合計為新臺幣9,999元\n"
    )
    merchants = {item.merchant for item in _transactions(text)}
    assert "國泰世華網路轉帳繳款" in merchants
    assert "好市多台中店" in merchants


def test_parse_preserves_transactions_when_no_later_section_exists() -> None:
    text = (
        "消費明細\n2026/01/15 2026/01/15 星巴克 120\n2026/01/20 2026/01/20 全聯 500\n"
    )
    assert [item.merchant for item in _transactions(text)] == ["星巴克", "全聯"]
