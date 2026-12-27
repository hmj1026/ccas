"""SinopacV1Parser unit tests.

Tests public parse/can_parse paths and text/table extraction behavior
using text fixtures, not real PDFs.
"""

import logging
from datetime import date
from typing import cast

import pytest

from ccas.parser.base import ParseError
from ccas.parser.pages import StatementPage
from ccas.parser.result import TransactionItem

from .conftest import (
    EXPECTED_SINOPAC_BILLING_MONTH,
    EXPECTED_SINOPAC_DUE_DATE,
    EXPECTED_SINOPAC_EXTRA_COLUMN_TOTAL_AMOUNT,
    EXPECTED_SINOPAC_REAL_BILLING_MONTH,
    EXPECTED_SINOPAC_REAL_DUE_DATE,
    EXPECTED_SINOPAC_REAL_TOTAL_AMOUNT,
    EXPECTED_SINOPAC_TOTAL_AMOUNT,
    SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT,
    SINOPAC_FIRST_PAGE_TEXT,
    SINOPAC_NON_SINOPAC_PAGE_TEXT,
    SINOPAC_REAL_FIRST_PAGE_TEXT,
    SINOPAC_REAL_TXN_PAGE_TEXT,
    SINOPAC_SUMMARY_MISSING_DUE_DATE_TEXT,
    SINOPAC_SUMMARY_MISSING_TOTAL_TEXT,
    SINOPAC_TABLE_HEADER_ROW,
    SINOPAC_TRANSACTION_ROWS,
    make_mock_page,
    make_statement_pages,
    parse_fixture_result,
    parse_fixture_transactions,
)


def _make_parser():
    """Import and instantiate SinopacV1Parser (deferred import)."""
    from ccas.parser.banks.sinopac_v1 import SinopacV1Parser

    return SinopacV1Parser()


_SINOPAC_ROC_SUMMARY_TEXT = (
    "永豐銀行 信用卡帳單\n"
    "115年03月份帳單\n"
    "繳款截止日：115/03/27\n"
    "本期應繳總額：NT$ 1,000\n"
)


# -- can_parse / identification tests --


class TestCanParse:
    def test_can_parse_identifies_and_rejects_statements(self):
        parser = _make_parser()
        cases = [
            ("sinopac", SINOPAC_FIRST_PAGE_TEXT, True),
            ("non_sinopac", SINOPAC_NON_SINOPAC_PAGE_TEXT, False),
            ("empty_text", "", False),
            ("partial_match", "永豐銀行 一般服務", False),
        ]
        for label, text, expected in cases:
            actual = parser.can_parse(make_statement_pages(make_mock_page(text)))
            assert actual is expected, (
                f"case {label!r}: expected {expected}, got {actual}"
            )

    def test_can_parse_handles_empty_and_unreadable_pages(self):
        parser = _make_parser()

        assert parser.can_parse(make_statement_pages()) is False

        mock_page = make_mock_page("")
        mock_page.text.side_effect = Exception("page read failure")
        assert parser.can_parse(make_statement_pages(mock_page)) is False


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_summary_gregorian_and_roc(self):
        parser = _make_parser()

        gregorian = parse_fixture_result(
            parser, [make_mock_page(SINOPAC_FIRST_PAGE_TEXT)]
        )
        assert gregorian.billing_month == EXPECTED_SINOPAC_BILLING_MONTH
        assert gregorian.total_amount == EXPECTED_SINOPAC_TOTAL_AMOUNT
        assert gregorian.due_date == EXPECTED_SINOPAC_DUE_DATE

        roc = parse_fixture_result(parser, [make_mock_page(_SINOPAC_ROC_SUMMARY_TEXT)])
        assert roc.billing_month == "2026-03"
        assert roc.due_date == date(2026, 3, 27)

    def test_raises_on_missing_summary_fields(self):
        parser = _make_parser()
        missing_month_text = (
            "永豐銀行 信用卡帳單\n繳費截止日：2026/04/20\n本期應繳總額：NT$ 100\n"
        )
        cases = [
            ("missing_due_date", SINOPAC_SUMMARY_MISSING_DUE_DATE_TEXT, "繳費截止日"),
            ("missing_total", SINOPAC_SUMMARY_MISSING_TOTAL_TEXT, "應繳總額"),
            ("missing_billing_month", missing_month_text, "帳單月份"),
        ]
        for label, text, match in cases:
            with pytest.raises(ParseError, match=match):
                parse_fixture_result(parser, [make_mock_page(text)])
            assert label  # keeps failure context explicit


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [SINOPAC_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_table_transactions_single_and_multi_page(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser, self._make_pages_with_table(SINOPAC_TRANSACTION_ROWS), 2026, 3
        )
        assert len(txns) == 3
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 420
        assert txns[0].trans_date == date(2026, 3, 1)
        assert txns[0].posting_date == date(2026, 3, 3)
        assert txns[0].card_last4 == "5678"

        comma_txns = parse_fixture_transactions(
            parser, self._make_pages_with_table([SINOPAC_TRANSACTION_ROWS[1]]), 2026, 3
        )
        assert len(comma_txns) == 1
        assert comma_txns[0].amount == 1280

        table1 = [SINOPAC_TABLE_HEADER_ROW, SINOPAC_TRANSACTION_ROWS[0]]
        table2 = [SINOPAC_TABLE_HEADER_ROW, SINOPAC_TRANSACTION_ROWS[1]]
        multi_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page("", tables=[table1]),
                    make_mock_page("", tables=[table2]),
                ],
            ),
            2026,
            3,
        )
        assert len(multi_txns) == 2

    def test_returns_empty_for_no_tables_or_non_txn_table(self):
        parser = _make_parser()
        cases = [
            ("no_tables", make_mock_page("no table content")),
            (
                "non_txn_table",
                make_mock_page("", tables=[[["欄位A", "欄位B"], ["1", "2"]]]),
            ),
        ]
        for label, page in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2026, 3
            )
            assert txns == (), f"case {label!r}: expected empty tuple, got {txns}"

    def test_skips_malformed_row_with_warning(self, caplog):
        parser = _make_parser()
        bad_row = ["03/01", "", "", "", "not-a-number"]
        pages = self._make_pages_with_table([bad_row])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 0
        assert "跳過" in caplog.text or "warning" in caplog.text.lower()


# -- parse full flow test --


class TestParse:
    def test_parse_returns_complete_result(self):
        parser = _make_parser()

        table = [SINOPAC_TABLE_HEADER_ROW, *SINOPAC_TRANSACTION_ROWS]
        mock_page = make_mock_page(SINOPAC_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "SINOPAC"
        assert result.billing_month == EXPECTED_SINOPAC_BILLING_MONTH
        assert result.total_amount == EXPECTED_SINOPAC_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_SINOPAC_DUE_DATE
        assert len(result.transactions) == 3


# -- Text fallback tier tests --


class TestTextTransactionTiers:
    """Drive the legacy tier-2/tier-3 text fallbacks via _extract_transactions."""

    def _pages(self, text: str) -> list[StatementPage]:
        return cast(list[StatementPage], [make_mock_page(text)])

    def test_tier2_legacy_full_format_and_invalid_rows(self):
        parser = _make_parser()
        text = (
            "2026/03/01 2026/03/05 商店一 100\n2026/03/02 2026/03/06 退款－商店二 50\n"
        )
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
        assert len(txns) == 2
        # 退款保留為負數明細（R26）。
        assert sorted(t.amount for t in txns) == [-50, 100]

        for label, bad_text in [
            ("invalid_date", "2026/13/45 2026/03/05 商店 100\n"),
            ("non_numeric_amount", "2026/03/01 2026/03/05 商店 ,\n"),
        ]:
            assert (
                parse_fixture_transactions(parser, self._pages(bad_text), 2026, 3) == ()
            ), f"case {label!r}: expected empty tuple"

    def test_tier3_simple_format_and_invalid_date(self):
        parser = _make_parser()
        text = "2026/03/01 商店一 100\n2026/03/02 退款－商店二 50\n"
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
        assert len(txns) == 2
        assert sorted(t.amount for t in txns) == [-50, 100]

        assert (
            parse_fixture_transactions(
                parser, self._pages("2026/13/45 商店 100\n"), 2026, 3
            )
            == ()
        )


# -- Real-PDF text edge tests --


class TestRealTextEdges:
    """Edge branches inside the tier-1 real MM/DD text parser."""

    def _pages(self, text: str) -> list[StatementPage]:
        return cast(list[StatementPage], [make_mock_page(text)])

    def test_installment_rows_and_amount_shapes(self):
        parser = _make_parser()
        cases = [
            (
                "nonfinal_with_merchant_code_1",
                "12/12 01/14 3305 6- 2 期 : 樂購蝦皮股＊ｇｓｅｖ 01009007 1,625 6,500",
                1625,
                "6- 2 期 : 樂購蝦皮股＊ｇｓｅｖ 01009007",
            ),
            (
                "nonfinal_with_merchant_code_2",
                "12/17 01/21 3305 6- 2 期 : 樂購蝦皮股＊ｇｓｅｖ 01009007 483 1,932",
                483,
                "6- 2 期 : 樂購蝦皮股＊ｇｓｅｖ 01009007",
            ),
            (
                "final_3_of_3",
                "06/14 08/20 3305 3- 3 期 : ＰＣＨＯＭＥ１ 01008015 430",
                430,
                "3- 3 期 : ＰＣＨＯＭＥ１ 01008015",
            ),
            (
                "final_6_of_6",
                "04/01 10/09 3305 6- 6 期 : １１４牌照稅 660890870064 1,871",
                1871,
                "6- 6 期 : １１４牌照稅 660890870064",
            ),
            (
                "nonfinal_positive",
                "12/12 01/14 3305 6- 2 期 : X 1,625 6,500",
                1625,
                "6- 2 期 : X",
            ),
            (
                "nonfinal_negative",
                "12/12 01/14 3305 6- 2 期 : X -1,625 -6,500",
                -1625,
                "6- 2 期 : X",
            ),
            (
                "nonfinal_with_fx_trailer",
                "12/12 01/14 3305 6- 2 期 : X 1,625 6,500 01/15 JPY10,000.00",
                1625,
                "6- 2 期 : X",
            ),
        ]
        for label, line, expected_amount, expected_merchant in cases:
            txns = parse_fixture_transactions(parser, self._pages(line), 2026, 12)
            assert len(txns) == 1, f"case {label!r}: expected 1 txn, got {len(txns)}"
            assert txns[0].amount == expected_amount, f"case {label!r}: amount mismatch"
            assert txns[0].merchant == expected_merchant, (
                f"case {label!r}: merchant mismatch"
            )
            assert txns[0].installment_current is None, (
                f"case {label!r}: installment_current"
            )
            assert txns[0].installment_total is None, (
                f"case {label!r}: installment_total"
            )

    def test_nonfinal_installment_without_balance_preserves_merchant_code_and_warns(
        self, caplog
    ):
        parser = _make_parser()
        line = "12/12 01/14 3305 6- 2 期 : 蝦皮 01009007 1,625"

        with caplog.at_level("WARNING"):
            txns = parse_fixture_transactions(parser, self._pages(line), 2026, 12)

        assert len(txns) == 1
        assert txns[0].amount == 1625
        assert txns[0].merchant == "6- 2 期 : 蝦皮 01009007"
        warnings = [
            record
            for record in caplog.records
            if record.levelname == "WARNING"
            and "找不到摘要列" not in record.getMessage()
        ]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "期數 2/6" in message
        for sensitive_text in ("蝦皮", "01009007", "1,625"):
            assert sensitive_text not in message

    def test_fx_trailer_and_domestic_rows(self):
        parser = _make_parser()

        fx_with_fee = (
            "11/03 11/05 1234 SHOP TOKYO 1,234 11/04 JPY12,345.00\n"
            "11/03 11/05 1234 SHOP TOKYO 國外交易服務費 18\n"
        )
        txns = parse_fixture_transactions(parser, self._pages(fx_with_fee), 2026, 12)
        assert len(txns) == 2
        purchase, fee = txns
        assert purchase.trans_date == date(2026, 11, 3)
        assert purchase.posting_date == date(2026, 11, 5)
        assert purchase.card_last4 == "1234"
        assert purchase.merchant == "SHOP TOKYO"
        assert purchase.amount == 1234
        assert fee.merchant == "SHOP TOKYO 國外交易服務費"
        assert fee.amount == 18

        single_cases = [
            (
                "fx_without_card_last4",
                "11/03 11/05 SHOP TOKYO 1,234 11/04 JPY12,345.00\n",
                "SHOP TOKYO",
                1234,
                None,
            ),
            (
                "domestic_digits_merchant",
                "11/03 11/05 SHOP 123 1,234\n",
                "SHOP 123",
                1234,
                None,
            ),
            (
                "fx_refund_negative",
                "11/03 11/05 1234 SHOP REFUND -1,234 11/04 JPY12,345.00\n",
                "SHOP REFUND",
                -1234,
                "1234",
            ),
        ]
        for (
            label,
            text,
            expected_merchant,
            expected_amount,
            expected_card,
        ) in single_cases:
            single = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
            assert len(single) == 1, f"case {label!r}: expected 1 txn"
            assert single[0].merchant == expected_merchant, f"case {label!r}: merchant"
            assert single[0].amount == expected_amount, f"case {label!r}: amount"
            assert single[0].card_last4 == expected_card, f"case {label!r}: card_last4"

    def test_skips_invalid_dates_and_summary_rows(self):
        parser = _make_parser()
        cases = [
            # group(1) "1/2" fails the strict 2-digit MM/DD regex -> trans_date None.
            ("single_digit_mmdd", "1/2 1/2 商店 100\n"),
            (
                "summary_total_rows",
                "03/05 03/05 本期應繳金額合計 12,579\n03/06 03/06 小計 100\n",
            ),
            # group(1) "13/45" matches the regex but date() raises -> swallowed.
            ("invalid_mmdd_value", "13/45 03/05 商店 100\n"),
        ]
        for label, text in cases:
            txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
            assert txns == (), f"case {label!r}: expected empty tuple, got {txns}"


class TestForeignTrailersAndSections:
    """Tests for issue #212: 3-decimal FX trailers and skipping foreign sections."""

    def _pages(self, text: str) -> list[StatementPage]:
        return cast(list[StatementPage], [make_mock_page(text)])

    def test_twd_section_rows(self):
        parser = _make_parser()
        cases = [
            (
                "jpy_3dec_1",
                "03/10 03/17 3305 AMAZON CO JP 745 03/12 JPY3,716.000",
                745,
                "AMAZON CO JP",
            ),
            (
                "jpy_3dec_2",
                "03/12 03/18 3305 AMAZON CO JP 1,453 03/16 JPY7,207.000",
                1453,
                "AMAZON CO JP",
            ),
            (
                "usd_3dec",
                "11/02 11/05 0813 SHOPUS 1,234 11/03 USD40.590",
                1234,
                "SHOPUS",
            ),
            (
                "usd_3dec_refund",
                "05/02 05/05 0813 SHOPUS -321 05/03 USD10.000",
                -321,
                "SHOPUS",
            ),
            (
                "jpy_2dec",
                "09/18 09/20 3305 SHOP JP 1,111 09/19 JPY5,000.00",
                1111,
                "SHOP JP",
            ),
            (
                "foreign_fee",
                "03/10 03/17 3305 AMAZON CO JP 國外交易服務費 11",
                11,
                "AMAZON CO JP 國外交易服務費",
            ),
            (
                "autopay_negative",
                "03/27 03/27 永豐自扣已入帳，謝謝！ -12,579",
                -12579,
                "永豐自扣已入帳，謝謝！",
            ),
        ]
        for label, line, expected_amount, expected_merchant in cases:
            text = f"臺幣\n消費日 入帳起息日 卡號末四碼 帳單說明 臺幣金額\n{line}\n"
            txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
            assert len(txns) == 1, f"case {label!r}: expected 1 txn"
            assert txns[0].amount == expected_amount, f"case {label!r}: amount"
            assert txns[0].merchant == expected_merchant, f"case {label!r}: merchant"

    def test_foreign_currency_section_skipped_with_warning_and_twd_resume(self, caplog):
        parser = _make_parser()
        usd_text = (
            "臺幣\n"
            "消費日 入帳起息日 卡號末四碼 帳單說明 臺幣金額\n"
            "03/10 03/17 3305 AMAZON CO JP 745 03/12 JPY3,716.000\n"
            "03/10 03/17 3305 AMAZON CO JP 國外交易服務費 11\n"
            "您的正卡，本期應繳金額合計 18,479\n"
            "美元\n"
            "入帳 卡號\n"
            "消費日 帳單說明 美元金額 折算日 消費地 幣別 金額\n"
            "起息日 末四碼\n"
            "11/29 11/29 永豐自扣已入帳，謝謝！ -40.59\n"
            "12/01 12/01 0305 幣倍卡國外消費回饋金入帳戶 0.80\n"
            "03/05 03/07 0305 AMAZON.CO.JP TOKYO JP 123.45 03/06 JP JPY 18,000.00\n"
            "您的正卡，本期應繳金額合計 0.80\n"
        )
        with caplog.at_level("WARNING"):
            txns = parse_fixture_transactions(parser, self._pages(usd_text), 2026, 3)

        assert [t.amount for t in txns] == [745, 11]
        warnings = [
            r
            for r in caplog.records
            if r.levelname == "WARNING" and "找不到摘要列" not in r.getMessage()
        ]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "美元" in msg and "3" in msg
        for forbidden in (
            "永豐自扣",
            "幣倍卡",
            "AMAZON.CO.JP",
            "-40.59",
            "0.80",
            "123.45",
            "18,000.00",
        ):
            assert forbidden not in msg

        caplog.clear()
        jpy_text = (
            "日圓\n"
            "11/29 11/29 0305 SHOP JP 1,000\n"
            "臺幣\n"
            "03/10 03/17 3305 AMAZON CO JP 745 03/12 JPY3,716.000\n"
        )
        with caplog.at_level("WARNING"):
            jpy_txns = parse_fixture_transactions(
                parser, self._pages(jpy_text), 2026, 3
            )

        assert [t.amount for t in jpy_txns] == [745]
        jpy_warnings = [
            r
            for r in caplog.records
            if r.levelname == "WARNING" and "找不到摘要列" not in r.getMessage()
        ]
        assert len(jpy_warnings) == 1
        assert "日圓" in jpy_warnings[0].getMessage()
        assert "1" in jpy_warnings[0].getMessage()

    def test_all_foreign_currency_labels_skip_section(self, caplog):
        parser = _make_parser()
        labels = [
            "美元",
            "日圓",
            "歐元",
            "英鎊",
            "澳幣",
            "人民幣",
            "港幣",
            "加幣",
            "新加坡幣",
            "紐幣",
            "瑞士法郎",
            "泰銖",
            "韓元",
        ]
        for currency_label in labels:
            caplog.clear()
            text = (
                f"{currency_label}\n"
                "11/29 11/29 0305 SHOP FOREIGN 10.00\n"
                "您的正卡，本期應繳金額合計 10.00\n"
            )
            with caplog.at_level("WARNING"):
                txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)

            assert txns == (), f"currency {currency_label!r}: expected empty txns"
            warnings = [
                r
                for r in caplog.records
                if r.levelname == "WARNING" and "找不到摘要列" not in r.getMessage()
            ]
            assert len(warnings) == 1, (
                f"currency {currency_label!r}: expected 1 warning"
            )
            msg = warnings[0].getMessage()
            assert currency_label in msg and "1" in msg, (
                f"currency {currency_label!r}: {msg}"
            )

    def test_foreign_section_across_pages(self) -> None:
        parser = _make_parser()
        for end in ("您的正卡，本期應繳金額合計 1.00", "臺幣"):
            for bad in ("", "03/10 03/17 UNKNOWN"):
                pages = make_statement_pages(
                    make_mock_page(SINOPAC_FIRST_PAGE_TEXT + "美元\n"),
                    make_mock_page(
                        "03/01 03/02 1234 國外交易服務費 -1.00\n"
                        f"{end}\n"
                        "03/10 03/17 3305 AMAZON CO JP 745 03/12 JPY3,716.000\n"
                        "03/10 03/17 3305 AMAZON CO JP 國外交易服務費 11\n"
                        f"{bad}\n"
                    ),
                )
                result = parser.parse(pages)
                label = f"end={end!r}, bad={bad!r}"
                assert [t.amount for t in result.transactions] == [745, 11], label
                assert result.skipped_foreign_txn_count == 1, label
                assert result.unmatched_row_count == int(bool(bad)), label


# -- Real-PDF format tests --


class TestRealPdfFormat:
    """Tests exercising the actual SINOPAC PDF layout sampled from production."""

    def test_extracts_real_summary_transactions_and_cross_year_mmdd(self):
        parser = _make_parser()
        summary_page = make_mock_page(SINOPAC_REAL_FIRST_PAGE_TEXT)
        txn_page = make_mock_page(SINOPAC_REAL_TXN_PAGE_TEXT)

        summary = parse_fixture_result(parser, [summary_page])
        assert summary.billing_month == EXPECTED_SINOPAC_REAL_BILLING_MONTH
        assert summary.total_amount == EXPECTED_SINOPAC_REAL_TOTAL_AMOUNT
        assert summary.due_date == EXPECTED_SINOPAC_REAL_DUE_DATE

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [summary_page, txn_page]), 2026, 3
        )
        # 退款政策（R26）：3 筆消費 + 1 筆退款（-7147）；頁尾摘要列排除。
        assert len(txns) == 4
        amounts = [t.amount for t in txns]
        assert {500, 975, 1188, -7147}.issubset(amounts)
        refund = next(t for t in txns if t.amount < 0)
        assert refund.merchant.startswith("永豐自扣")
        txn_with_card = next(t for t in txns if t.amount == 500)
        assert txn_with_card.card_last4 == "4300"
        assert txn_with_card.merchant.startswith("悠遊卡")

        # Jan statement with Dec transactions -> previous calendar year.
        cross_year_page = make_mock_page(
            "12/28 12/30 跨年商店 120\n01/05 01/06 一月商店 80\n"
        )
        cross_txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [cross_year_page]), 2026, 1
        )
        assert len(cross_txns) == 2
        dec = next(t for t in cross_txns if t.merchant == "跨年商店")
        assert dec.trans_date == date(2025, 12, 28)
        assert dec.posting_date == date(2025, 12, 30)
        jan = next(t for t in cross_txns if t.merchant == "一月商店")
        assert jan.trans_date == date(2026, 1, 5)

    def test_extra_column_summary_falls_back_to_keyword(self, caplog):
        """摘要列欄位數異動（8 欄）時拒用位置 group(6)，退化到 keyword 路徑。"""
        parser = _make_parser()
        page = make_mock_page(SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT)

        with caplog.at_level(logging.WARNING):
            result = parse_fixture_result(parser, [page])

        assert result.total_amount == EXPECTED_SINOPAC_EXTRA_COLUMN_TOTAL_AMOUNT
        assert result.total_amount != 12579
        assert caplog.text


def test_foreign_section_page_transitions() -> None:
    parser = _make_parser()

    twd_resume_pages = make_statement_pages(
        make_mock_page(SINOPAC_FIRST_PAGE_TEXT + "美元\n03/01 03/02 1234 SHOP 1.20"),
        make_mock_page(
            "消費日 入帳起息日 卡號末四碼 帳單說明 臺幣金額\n"
            "03/03 03/04 1234 STORE 350\n03/05 03/06 5678 MARKET 200"
        ),
    )
    resumed = parser.parse(twd_resume_pages)
    assert resumed.transactions == (
        TransactionItem(
            date(2026, 3, 3), "STORE", 350, date(2026, 3, 4), card_last4="1234"
        ),
        TransactionItem(
            date(2026, 3, 5), "MARKET", 200, date(2026, 3, 6), card_last4="5678"
        ),
    )
    assert resumed.skipped_foreign_txn_count == 1
    assert resumed.unmatched_row_count == 0

    open_pages = make_statement_pages(
        make_mock_page(SINOPAC_FIRST_PAGE_TEXT + "03/01 03/02 1234 SHOP 100\n美元"),
        make_mock_page("03/03 03/04 1234 國外交易服務費 -1.20"),
    )
    stayed_open = parser.parse(open_pages)
    assert stayed_open.skipped_foreign_txn_count == 1
    assert stayed_open.unmatched_row_count == 0


def test_usd_amount_header_continues_and_reopens_foreign_section(caplog) -> None:
    header = "消費日 帳單說明 美元金額 折算日 消費地 幣別 金額\n"
    pages = make_statement_pages(
        make_mock_page(SINOPAC_FIRST_PAGE_TEXT + "美元\n03/01 03/02 1234 SHOP 1.20"),
        make_mock_page(
            header + "03/03 03/04 1234 SHOP 2.30\n"
            "臺幣\n03/05 03/06 1234 STORE 350\n" + header + "03/07 03/08 1234 SHOP 3.40"
        ),
    )
    result = _make_parser().parse(pages)
    assert result.skipped_foreign_txn_count == 3
    assert result.unmatched_row_count == 0
    assert sum("略過永豐外幣帳單區塊" in message for message in caplog.messages) == 2
