"""Tests for Cathay v1 parser cropping / header heuristics."""

from __future__ import annotations

from ccas.parser.banks.cathay_v1 import (
    _NON_TRANSACTION_SECTION_ANCHORS,
    _crop_transaction_section,
    _is_transaction_table,
)


def test_crop_removes_installment_heading_section() -> None:
    text = (
        "消費明細\n"
        "01/15 星巴克 120\n"
        "01/20 全聯 500\n"
        "帳單分期資訊\n"
        "帳單分期 12-12 33,293 2,774\n"
    )
    cropped = _crop_transaction_section(text)
    assert "星巴克" in cropped
    assert "全聯" in cropped
    assert "帳單分期" not in cropped


def test_crop_removes_installment_section() -> None:
    text = (
        "消費明細\n"
        "01/15 星巴克 120\n"
        "01/20 全聯 500\n"
        "◎ 台端本期帳單分期未到期本金總餘額合計為新臺幣22,192元，"
        "各分期產品未到期資訊如次：\n"
        "消費日 分期交易摘要 分期總金額 未到期本金 總費用年百分率 卡號後四碼\n"
        "113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n"
    )
    cropped = _crop_transaction_section(text)
    assert "星巴克" in cropped
    assert "全聯" in cropped
    assert "分期交易摘要" not in cropped
    assert "33,293" not in cropped


def test_crop_keeps_in_table_installment_and_crops_post_table_summary() -> None:
    text = (
        "03/04 03/04 本行自動扣繳 -5,968\n"
        "12/09 03/14 帳單分期 04/12 2,774 TW TWD\n"
        "02/15 02/18 商店甲 156 1234 5678 TW TWD\n"
        "本期應繳總額 4,476\n"
        "◎ 台端本期帳單分期未到期本金總餘額合計為新臺幣22,192元，"
        "各分期產品未到期資訊如次：\n"
        "消費日 分期交易摘要 分期總金額 未到期本金 總費用年百分率 卡號後四碼\n"
        "113/12/09 帳單分期 05-12 33,293 22,192 6.00% 1234\n"
    )
    cropped = _crop_transaction_section(text)
    assert "商店甲" in cropped
    assert "帳單分期 04/12" in cropped
    assert "分期交易摘要" not in cropped
    assert "33,293" not in cropped


def test_crop_removes_reward_sections() -> None:
    for anchor in ("紅利點數", "優惠回饋", "本期回饋", "累積紅利", "循環信用"):
        text = f"消費明細\n01/15 星巴克 120\n{anchor}\n抽獎活動 100\n"
        cropped = _crop_transaction_section(text)
        assert "星巴克" in cropped
        assert anchor not in cropped


def test_crop_ignores_anchor_before_transaction_table() -> None:
    text = (
        "紅利點數 0 0 0 0 0\n"
        "上期帳單總額 2,192\n"
        "05/01 05/02 國泰世華網路轉帳繳款 -2,192\n"
        "04/28 04/29 好市多台中店 2,207 3049 TW TWD\n"
        "◎台端本期帳單分期未到期本金總餘額合計為新臺幣9,999元\n"
    )
    cropped = _crop_transaction_section(text)
    assert "國泰世華網路轉帳繳款" in cropped
    assert "好市多台中店" in cropped
    assert "未到期本金" not in cropped


def test_crop_is_noop_when_no_anchor() -> None:
    text = "消費明細\n01/15 星巴克 120\n01/20 全聯 500\n"
    assert _crop_transaction_section(text) == text


def test_non_transaction_anchors_contains_expected_set() -> None:
    assert "帳單分期資訊" in _NON_TRANSACTION_SECTION_ANCHORS
    assert "台端本期帳單分期未到期本金" in _NON_TRANSACTION_SECTION_ANCHORS
    assert "分期交易摘要" in _NON_TRANSACTION_SECTION_ANCHORS
    assert "紅利點數" in _NON_TRANSACTION_SECTION_ANCHORS
    assert "優惠回饋" in _NON_TRANSACTION_SECTION_ANCHORS


def test_is_transaction_table_requires_date_and_amount_headers() -> None:
    assert _is_transaction_table([["交易日", "商店名稱", "金額"]])
    assert _is_transaction_table([["消費日", "商店", "新臺幣金額"]])


def test_is_transaction_table_rejects_amount_only_header() -> None:
    assert not _is_transaction_table([["項目", "金額"]])
    assert not _is_transaction_table([["分期期數", "本期應付金額", "剩餘期數"]])


def test_is_transaction_table_rejects_date_only_header() -> None:
    assert not _is_transaction_table([["交易日", "商店"]])
