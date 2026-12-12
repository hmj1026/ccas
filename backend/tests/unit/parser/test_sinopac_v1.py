"""SinopacV1Parser unit tests.

Tests internal methods (_identify, _extract_summary, _extract_transactions)
using text fixtures, not real PDFs.
"""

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


# -- _identify tests --


class TestIdentify:
    def test_identifies_sinopac_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(SINOPAC_FIRST_PAGE_TEXT))
            )
            is True
        )

    def test_rejects_non_sinopac_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(SINOPAC_NON_SINOPAC_PAGE_TEXT))
            )
            is False
        )

    def test_rejects_empty_text(self):
        parser = _make_parser()
        assert parser.can_parse(make_statement_pages(make_mock_page(""))) is False

    def test_rejects_partial_match(self):
        parser = _make_parser()
        assert (
            parser.can_parse(make_statement_pages(make_mock_page("永豐銀行 一般服務")))
            is False
        )


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_billing_month_total_due_date(self):
        parser = _make_parser()
        page = make_mock_page(SINOPAC_FIRST_PAGE_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == EXPECTED_SINOPAC_BILLING_MONTH
        assert result.total_amount == EXPECTED_SINOPAC_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_SINOPAC_DUE_DATE

    def test_raises_on_missing_due_date(self):
        parser = _make_parser()
        page = make_mock_page(SINOPAC_SUMMARY_MISSING_DUE_DATE_TEXT)

        with pytest.raises(ParseError, match="繳費截止日"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_total_amount(self):
        parser = _make_parser()
        page = make_mock_page(SINOPAC_SUMMARY_MISSING_TOTAL_TEXT)

        with pytest.raises(ParseError, match="應繳總額"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_billing_month(self):
        parser = _make_parser()
        text = "永豐銀行 信用卡帳單\n繳費截止日：2026/04/20\n本期應繳總額：NT$ 100\n"
        page = make_mock_page(text)

        with pytest.raises(ParseError, match="帳單月份"):
            parse_fixture_result(parser, [page])


class TestRocSummaryHelpers:
    """民國年摘要解析經公開 parse 路徑驗證。"""

    def test_extract_billing_month_roc_year(self):
        parser = _make_parser()
        page = make_mock_page(_SINOPAC_ROC_SUMMARY_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == "2026-03"

    def test_extract_due_date_roc_year(self):
        parser = _make_parser()
        page = make_mock_page(_SINOPAC_ROC_SUMMARY_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.due_date == date(2026, 3, 27)


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [SINOPAC_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_basic_transactions(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(SINOPAC_TRANSACTION_ROWS)

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 3
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 420
        assert txns[0].trans_date == date(2026, 3, 1)
        assert txns[0].posting_date == date(2026, 3, 3)
        assert txns[0].card_last4 == "5678"

    def test_extracts_transaction_with_comma_amount(self):
        parser = _make_parser()
        pages = self._make_pages_with_table([SINOPAC_TRANSACTION_ROWS[1]])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 1
        assert txns[0].amount == 1280

    def test_returns_empty_tuple_for_no_tables(self):
        parser = _make_parser()
        page = make_mock_page("no table content")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert txns == ()

    def test_skips_malformed_row_with_warning(self, caplog):
        parser = _make_parser()
        bad_row = ["03/01", "", "", "", "not-a-number"]
        pages = self._make_pages_with_table([bad_row])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 0
        assert "跳過" in caplog.text or "warning" in caplog.text.lower()

    def test_multi_page_transactions(self):
        parser = _make_parser()
        table1 = [SINOPAC_TABLE_HEADER_ROW, SINOPAC_TRANSACTION_ROWS[0]]
        table2 = [SINOPAC_TABLE_HEADER_ROW, SINOPAC_TRANSACTION_ROWS[1]]
        page1 = make_mock_page("", tables=[table1])
        page2 = make_mock_page("", tables=[table2])

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page1, page2]), 2026, 3
        )

        assert len(txns) == 2


# -- can_parse tests --


class TestCanParse:
    def test_can_parse_returns_true_for_sinopac(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(SINOPAC_FIRST_PAGE_TEXT)
        assert parser.can_parse(make_statement_pages(mock_page)) is True

    def test_can_parse_returns_false_for_non_sinopac(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(SINOPAC_NON_SINOPAC_PAGE_TEXT)
        assert parser.can_parse(make_statement_pages(mock_page)) is False

    def test_can_parse_returns_false_on_error(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page("")
        mock_page.text.side_effect = Exception("page read failure")
        assert parser.can_parse(make_statement_pages(mock_page)) is False


# -- parse full flow test --


class TestParse:
    def test_parse_returns_complete_result(self, tmp_path):
        parser = _make_parser()

        table = [SINOPAC_TABLE_HEADER_ROW, *SINOPAC_TRANSACTION_ROWS]
        mock_page = make_mock_page(SINOPAC_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "SINOPAC"
        assert result.billing_month == EXPECTED_SINOPAC_BILLING_MONTH
        assert result.total_amount == EXPECTED_SINOPAC_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_SINOPAC_DUE_DATE
        assert len(result.transactions) == 3


# -- Real-PDF format tests (no-colon due date, row-based total, MM/DD txns) --


# -- Helper-function unit tests (added for branch coverage) --


class TestCanParseEmptyPdf:
    def test_returns_false_for_pdf_without_pages(self, tmp_path):
        parser = _make_parser()

        assert parser.can_parse(make_statement_pages()) is False


class TestExtractTransactionsSkipNonTxnTable:
    def test_skips_table_without_keywords(self):
        parser = _make_parser()
        page = make_mock_page("", tables=[[["欄位A", "欄位B"], ["1", "2"]]])
        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )
        assert txns == ()


class TestTextTransactionTiers:
    """Drive the legacy tier-2/tier-3 text fallbacks via _extract_transactions."""

    def _pages(self, text: str) -> list[StatementPage]:
        return cast(list[StatementPage], [make_mock_page(text)])

    def test_tier2_legacy_full_format(self):
        parser = _make_parser()
        text = (
            "2026/03/01 2026/03/05 商店一 100\n2026/03/02 2026/03/06 退款－商店二 50\n"
        )
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
        assert len(txns) == 2
        # 退款保留為負數明細（R26）。
        assert sorted(t.amount for t in txns) == [-50, 100]

    def test_tier2_invalid_date_skipped(self):
        parser = _make_parser()
        txns = parse_fixture_transactions(
            parser, self._pages("2026/13/45 2026/03/05 商店 100\n"), 2026, 3
        )
        assert txns == ()

    def test_tier2_non_numeric_amount_skipped(self):
        parser = _make_parser()
        txns = parse_fixture_transactions(
            parser, self._pages("2026/03/01 2026/03/05 商店 ,\n"), 2026, 3
        )
        assert txns == ()

    def test_tier3_simple_format(self):
        parser = _make_parser()
        text = "2026/03/01 商店一 100\n2026/03/02 退款－商店二 50\n"
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
        assert len(txns) == 2
        assert sorted(t.amount for t in txns) == [-50, 100]

    def test_tier3_invalid_date_skipped(self):
        parser = _make_parser()
        txns = parse_fixture_transactions(
            parser, self._pages("2026/13/45 商店 100\n"), 2026, 3
        )
        assert txns == ()


class TestRealTextEdges:
    """Edge branches inside the tier-1 real MM/DD text parser."""

    def _pages(self, text: str) -> list[StatementPage]:
        return cast(list[StatementPage], [make_mock_page(text)])

    @pytest.mark.parametrize(
        ("line", "expected_amount", "expected_merchant"),
        [
            (
                "12/12 01/14 3305 6- 2 期 : 樂購蝦皮股＊ｇｓｅｖ 01009007 1,625 6,500",
                1625,
                "6- 2 期 : 樂購蝦皮股＊ｇｓｅｖ 01009007",
            ),
            (
                "12/17 01/21 3305 6- 2 期 : 樂購蝦皮股＊ｇｓｅｖ 01009007 483 1,932",
                483,
                "6- 2 期 : 樂購蝦皮股＊ｇｓｅｖ 01009007",
            ),
            (
                "06/14 08/20 3305 3- 3 期 : ＰＣＨＯＭＥ１ 01008015 430",
                430,
                "3- 3 期 : ＰＣＨＯＭＥ１ 01008015",
            ),
            (
                "04/01 10/09 3305 6- 6 期 : １１４牌照稅 660890870064 1,871",
                1871,
                "6- 6 期 : １１４牌照稅 660890870064",
            ),
        ],
    )
    def test_installment_rows_use_current_amount_and_preserve_merchant_code(
        self, line: str, expected_amount: int, expected_merchant: str
    ):
        parser = _make_parser()
        txns = parse_fixture_transactions(parser, self._pages(line), 2026, 12)

        assert len(txns) == 1
        assert txns[0].amount == expected_amount
        assert txns[0].merchant == expected_merchant
        assert txns[0].installment_current is None
        assert txns[0].installment_total is None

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

    @pytest.mark.parametrize(
        ("line", "expected_amount", "expected_merchant"),
        [
            (
                "12/12 01/14 3305 6- 2 期 : X 1,625 6,500",
                1625,
                "6- 2 期 : X",
            ),
            (
                "12/12 01/14 3305 6- 2 期 : X -1,625 -6,500",
                -1625,
                "6- 2 期 : X",
            ),
            (
                "12/12 01/14 3305 6- 2 期 : X 1,625 6,500 01/15 JPY10,000.00",
                1625,
                "6- 2 期 : X",
            ),
        ],
    )
    def test_nonfinal_installment_amount_shapes(
        self, line: str, expected_amount: int, expected_merchant: str
    ):
        parser = _make_parser()
        txns = parse_fixture_transactions(parser, self._pages(line), 2026, 12)

        assert len(txns) == 1
        assert txns[0].amount == expected_amount
        assert txns[0].merchant == expected_merchant

    def test_trans_date_none_skipped(self):
        # group(1) "1/2" fails the strict 2-digit MM/DD regex → trans_date None.
        parser = _make_parser()
        txns = parse_fixture_transactions(
            parser, self._pages("1/2 1/2 商店 100\n"), 2026, 3
        )
        assert txns == ()

    def test_summary_total_row_skipped(self):
        parser = _make_parser()
        text = "03/05 03/05 本期應繳金額合計 12,579\n03/06 03/06 小計 100\n"
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
        assert txns == ()

    def test_fx_trailer_row_and_foreign_fee_are_kept(self):
        parser = _make_parser()
        text = (
            "11/03 11/05 1234 SHOP TOKYO 1,234 11/04 JPY12,345.00\n"
            "11/03 11/05 1234 SHOP TOKYO 國外交易服務費 18\n"
        )
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 12)

        assert len(txns) == 2
        purchase, fee = txns
        assert purchase.trans_date == date(2026, 11, 3)
        assert purchase.posting_date == date(2026, 11, 5)
        assert purchase.card_last4 == "1234"
        assert purchase.merchant == "SHOP TOKYO"
        assert purchase.amount == 1234
        assert fee.merchant == "SHOP TOKYO 國外交易服務費"
        assert fee.amount == 18

    def test_fx_trailer_row_without_card_last_four_is_kept(self):
        parser = _make_parser()
        text = "11/03 11/05 SHOP TOKYO 1,234 11/04 JPY12,345.00\n"
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)

        assert len(txns) == 1
        assert txns[0].merchant == "SHOP TOKYO"
        assert txns[0].amount == 1234
        assert txns[0].card_last4 is None

    def test_domestic_merchant_ending_in_digits_is_unchanged(self):
        parser = _make_parser()
        text = "11/03 11/05 SHOP 123 1,234\n"
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)

        assert len(txns) == 1
        assert txns[0].merchant == "SHOP 123"
        assert txns[0].amount == 1234

    def test_fx_trailer_refund_remains_negative(self):
        parser = _make_parser()
        text = "11/03 11/05 1234 SHOP REFUND -1,234 11/04 JPY12,345.00\n"
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)

        assert len(txns) == 1
        assert txns[0].merchant == "SHOP REFUND"
        assert txns[0].amount == -1234

    def test_invalid_mmdd_value_caught(self):
        # group(1) "13/45" matches the regex but date() raises → swallowed.
        parser = _make_parser()
        txns = parse_fixture_transactions(
            parser, self._pages("13/45 03/05 商店 100\n"), 2026, 3
        )
        assert txns == ()


class TestForeignTrailersAndSections:
    """Tests for issue #212: 3-decimal FX trailers and skipping foreign sections."""

    def _pages(self, text: str) -> list[StatementPage]:
        return cast(list[StatementPage], [make_mock_page(text)])

    @pytest.mark.parametrize(
        ("line", "expected_amount", "expected_merchant"),
        [
            (
                "03/10 03/17 3305 AMAZON CO JP 745 03/12 JPY3,716.000",
                745,
                "AMAZON CO JP",
            ),
            (
                "03/12 03/18 3305 AMAZON CO JP 1,453 03/16 JPY7,207.000",
                1453,
                "AMAZON CO JP",
            ),
            (
                "11/02 11/05 0813 SHOPUS 1,234 11/03 USD40.590",
                1234,
                "SHOPUS",
            ),
            (
                "05/02 05/05 0813 SHOPUS -321 05/03 USD10.000",
                -321,
                "SHOPUS",
            ),
            (
                "09/18 09/20 3305 SHOP JP 1,111 09/19 JPY5,000.00",
                1111,
                "SHOP JP",
            ),
            (
                "03/10 03/17 3305 AMAZON CO JP 國外交易服務費 11",
                11,
                "AMAZON CO JP 國外交易服務費",
            ),
            (
                "03/27 03/27 永豐自扣已入帳，謝謝！ -12,579",
                -12579,
                "永豐自扣已入帳，謝謝！",
            ),
        ],
    )
    def test_twd_section_rows(
        self, line: str, expected_amount: int, expected_merchant: str
    ):
        parser = _make_parser()
        text = f"臺幣\n消費日 入帳起息日 卡號末四碼 帳單說明 臺幣金額\n{line}\n"
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)

        assert len(txns) == 1
        assert txns[0].amount == expected_amount
        assert txns[0].merchant == expected_merchant

    def test_foreign_currency_section_skipped_with_warning(self, caplog):
        parser = _make_parser()
        text = (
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
            txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)

        assert len(txns) == 2
        assert [t.amount for t in txns] == [745, 11]

        warnings = [
            r
            for r in caplog.records
            if r.levelname == "WARNING" and "找不到摘要列" not in r.getMessage()
        ]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert "美元" in msg
        assert "3" in msg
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

    def test_foreign_currency_section_ends_at_twd_line(self, caplog):
        parser = _make_parser()
        text = (
            "日圓\n"
            "11/29 11/29 0305 SHOP JP 1,000\n"
            "臺幣\n"
            "03/10 03/17 3305 AMAZON CO JP 745 03/12 JPY3,716.000\n"
        )
        with caplog.at_level("WARNING"):
            txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)

        assert len(txns) == 1
        assert txns[0].amount == 745
        warnings = [
            r
            for r in caplog.records
            if r.levelname == "WARNING" and "找不到摘要列" not in r.getMessage()
        ]
        assert len(warnings) == 1
        assert "日圓" in warnings[0].getMessage()
        assert "1" in warnings[0].getMessage()

    @pytest.mark.parametrize(
        "currency_label",
        [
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
        ],
    )
    def test_all_foreign_currency_labels_skip_section(
        self, currency_label: str, caplog
    ):
        parser = _make_parser()
        text = (
            f"{currency_label}\n"
            "11/29 11/29 0305 SHOP FOREIGN 10.00\n"
            "您的正卡，本期應繳金額合計 10.00\n"
        )
        with caplog.at_level("WARNING"):
            txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)

        assert txns == ()
        warnings = [
            r
            for r in caplog.records
            if r.levelname == "WARNING" and "找不到摘要列" not in r.getMessage()
        ]
        assert len(warnings) == 1
        msg = warnings[0].getMessage()
        assert currency_label in msg
        assert "1" in msg

    @pytest.mark.parametrize("end", ["您的正卡，本期應繳金額合計 1.00", "臺幣"])
    @pytest.mark.parametrize("bad", ["", "03/10 03/17 UNKNOWN"])
    def test_foreign_section_across_pages(self, end: str, bad: str) -> None:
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
        result = _make_parser().parse(pages)
        assert [t.amount for t in result.transactions] == [745, 11]
        assert result.skipped_foreign_txn_count == 1
        assert result.unmatched_row_count == int(bool(bad))


# internal seam


class TestRealPdfFormat:
    """Tests exercising the actual SINOPAC PDF layout sampled from production."""

    def test_extracts_summary_without_colon(self):
        parser = _make_parser()
        page = make_mock_page(SINOPAC_REAL_FIRST_PAGE_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == EXPECTED_SINOPAC_REAL_BILLING_MONTH
        assert result.total_amount == EXPECTED_SINOPAC_REAL_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_SINOPAC_REAL_DUE_DATE

    def test_extracts_transactions_from_real_text_layout(self):
        parser = _make_parser()
        summary_page = make_mock_page(SINOPAC_REAL_FIRST_PAGE_TEXT)
        txn_page = make_mock_page(SINOPAC_REAL_TXN_PAGE_TEXT)
        pages = cast(
            list[StatementPage],
            [summary_page, txn_page],
        )

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        # 退款政策（R26）：退款列（永豐自扣 / 負數）保留為負數明細，而非丟棄。
        # 預期 3 筆消費 + 1 筆退款（-7147）；頁尾「本期應繳金額合計」摘要列仍排除。
        assert len(txns) == 4

        amounts = [t.amount for t in txns]
        assert 500 in amounts
        assert 975 in amounts
        assert 1188 in amounts
        # 退款保留為負數
        assert -7147 in amounts
        refund = next(t for t in txns if t.amount < 0)
        assert refund.merchant.startswith("永豐自扣")

        txn_with_card = next(t for t in txns if t.amount == 500)
        assert txn_with_card.card_last4 == "4300"
        assert txn_with_card.merchant.startswith("悠遊卡")

    def test_extra_column_summary_falls_back_to_keyword(self, caplog):
        """摘要列欄位數異動（8 欄）時拒用位置 group(6)，退化到 keyword 路徑。

        韌性修補：未來帳單版本插入欄位會使 group(6) 抓到錯誤金額；偵測到欄位
        數不符即 fallback 到 `本期應繳總額：NT$ ...` keyword，避免回報錯誤金額。
        """
        import logging

        parser = _make_parser()
        page = make_mock_page(SINOPAC_EXTRA_COLUMN_FIRST_PAGE_TEXT)

        with caplog.at_level(logging.WARNING):
            result = parse_fixture_result(parser, [page])

        assert result.total_amount == EXPECTED_SINOPAC_EXTRA_COLUMN_TOTAL_AMOUNT
        # 必須不是位置列 group(6)（12,579），證明沒被錯誤欄位污染。
        assert result.total_amount != 12579
        assert caplog.text  # 有 warning 記錄

    def test_cross_year_mmdd_real_text(self):
        """Jan statement with Dec transactions → previous calendar year.

        Regression: SINOPAC MM/DD paths always used billing_year, so a December
        transaction on a January statement was stamped with the wrong year.
        """
        parser = _make_parser()
        text = "12/28 12/30 跨年商店 120\n01/05 01/06 一月商店 80\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 1
        )

        assert len(txns) == 2
        dec = next(t for t in txns if t.merchant == "跨年商店")
        assert dec.trans_date == date(2025, 12, 28)
        assert dec.posting_date == date(2025, 12, 30)
        jan = next(t for t in txns if t.merchant == "一月商店")
        assert jan.trans_date == date(2026, 1, 5)


def test_twd_amount_header_ends_foreign_section_on_next_page() -> None:
    pages = make_statement_pages(
        make_mock_page(SINOPAC_FIRST_PAGE_TEXT + "美元\n03/01 03/02 1234 SHOP 1.20"),
        make_mock_page(
            "消費日 入帳起息日 卡號末四碼 帳單說明 臺幣金額\n"
            "03/03 03/04 1234 STORE 350\n03/05 03/06 5678 MARKET 200"
        ),
    )
    result = _make_parser().parse(pages)
    assert result.transactions == (
        TransactionItem(
            date(2026, 3, 3), "STORE", 350, date(2026, 3, 4), card_last4="1234"
        ),
        TransactionItem(
            date(2026, 3, 5), "MARKET", 200, date(2026, 3, 6), card_last4="5678"
        ),
    )
    assert result.skipped_foreign_txn_count == 1
    assert result.unmatched_row_count == 0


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


def test_foreign_section_stays_open_on_next_page_without_signal() -> None:
    pages = make_statement_pages(
        make_mock_page(SINOPAC_FIRST_PAGE_TEXT + "03/01 03/02 1234 SHOP 100\n美元"),
        make_mock_page("03/03 03/04 1234 國外交易服務費 -1.20"),
    )
    result = _make_parser().parse(pages)
    assert result.skipped_foreign_txn_count == 1
    assert result.unmatched_row_count == 0
