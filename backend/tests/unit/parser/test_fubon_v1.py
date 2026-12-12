"""FubonV1Parser unit tests.

Tests internal methods (_identify, _extract_summary, _extract_transactions)
using text fixtures, not real PDFs.
"""

from datetime import date
from typing import cast

import pytest

from ccas.parser.base import ParseError
from ccas.parser.pages import StatementPage
from ccas.shared.payment_rows import TransactionKind, classify_transaction

from .conftest import (
    EXPECTED_FUBON_REAL_BILLING_MONTH,
    EXPECTED_FUBON_REAL_DUE_DATE,
    EXPECTED_FUBON_REAL_TOTAL_AMOUNT,
    FUBON_EXPECTED_BILLING_MONTH,
    FUBON_EXPECTED_DUE_DATE,
    FUBON_EXPECTED_TOTAL_AMOUNT,
    FUBON_FIRST_PAGE_TEXT,
    FUBON_NON_FUBON_PAGE_TEXT,
    FUBON_REAL_PAGE1_TEXT,
    FUBON_REAL_PAGE2_TEXT,
    FUBON_SUMMARY_MISSING_DUE_DATE_TEXT,
    FUBON_SUMMARY_MISSING_TOTAL_TEXT,
    FUBON_TABLE_HEADER_ROW,
    FUBON_TRANSACTION_ROWS,
    make_mock_page,
    make_statement_pages,
    parse_fixture_result,
    parse_fixture_transactions,
)


def _make_parser():
    """Import and instantiate FubonV1Parser (deferred import)."""
    from ccas.parser.banks.fubon_v1 import FubonV1Parser

    return FubonV1Parser()


# -- _identify tests --


class TestIdentify:
    def test_identifies_fubon_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(FUBON_FIRST_PAGE_TEXT))
            )
            is True
        )

    def test_rejects_non_fubon_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(FUBON_NON_FUBON_PAGE_TEXT))
            )
            is False
        )

    def test_rejects_empty_text(self):
        parser = _make_parser()
        assert parser.can_parse(make_statement_pages(make_mock_page(""))) is False

    def test_rejects_partial_match(self):
        parser = _make_parser()
        assert (
            parser.can_parse(make_statement_pages(make_mock_page("台北富邦 一般服務")))
            is False
        )


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_billing_month_total_due_date(self):
        parser = _make_parser()
        page = make_mock_page(FUBON_FIRST_PAGE_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == FUBON_EXPECTED_BILLING_MONTH
        assert result.total_amount == FUBON_EXPECTED_TOTAL_AMOUNT
        assert result.due_date == FUBON_EXPECTED_DUE_DATE

    def test_raises_on_missing_due_date(self):
        parser = _make_parser()
        page = make_mock_page(FUBON_SUMMARY_MISSING_DUE_DATE_TEXT)

        with pytest.raises(ParseError, match="繳費截止日"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_total_amount(self):
        parser = _make_parser()
        page = make_mock_page(FUBON_SUMMARY_MISSING_TOTAL_TEXT)

        with pytest.raises(ParseError, match="應繳總額"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_billing_month(self):
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n繳費截止日：2026/04/15\n本期應繳總額：NT$ 100\n"
        )
        page = make_mock_page(text)

        with pytest.raises(ParseError, match="帳單月份"):
            parse_fixture_result(parser, [page])

    def test_extracts_roc_billing_month_and_due_date(self):
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年03月份帳單\n"
            "繳費截止日：115/04/15\n"
            "本期應繳總額：NT$ 9,200\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == "2026-03"
        assert result.total_amount == 9200
        assert result.due_date == date(2026, 4, 15)

    def test_extracts_real_pdf_summary(self):
        """Real FUBON PDF: tabular billing month, 繳款截止日 header, 元 suffix."""
        parser = _make_parser()
        page1 = make_mock_page(FUBON_REAL_PAGE1_TEXT)
        page2 = make_mock_page(FUBON_REAL_PAGE2_TEXT)

        result = parse_fixture_result(parser, [page1, page2])

        assert result.billing_month == EXPECTED_FUBON_REAL_BILLING_MONTH
        assert result.total_amount == EXPECTED_FUBON_REAL_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_FUBON_REAL_DUE_DATE

    def test_extracts_due_date_from_payment_deadline_label(self):
        """繳款期限 (without colon) should be recognized."""
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年04月份帳單\n"
            "繳款期限 115/04/24\n"
            "本期應繳總額：NT$ 100\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.due_date == date(2026, 4, 24)

    def test_extracts_due_date_from_payment_deadline_with_colon(self):
        """繳款期限：(with colon) should be recognized."""
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年04月份帳單\n"
            "繳款期限：115/04/24\n"
            "本期應繳總額：NT$ 100\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.due_date == date(2026, 4, 24)

    def test_extracts_due_date_no_colon_after_label(self):
        """繳款截止日 without colon should still match."""
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年04月份帳單\n"
            "繳款截止日 2026/04/24\n"
            "本期應繳總額：NT$ 100\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.due_date == date(2026, 4, 24)

    def test_extracts_total_with_yuan_suffix(self):
        """本期應繳總額 11,274元 (no NT$, with 元)."""
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年04月份帳單\n"
            "繳費截止日：115/04/24\n"
            "本期應繳總額 11,274元\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.total_amount == 11274

    def test_total_amount_prefers_current_period_over_previous(self):
        """「前期應繳總額」 appearing first must not be mistaken for the total.

        Regression: the generic 應繳總額 regex matches inside 前期應繳總額, so
        a 前-period line ahead of the 本-period line would be returned first.
        """
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年04月份帳單\n"
            "繳費截止日：115/04/24\n"
            "前期應繳總額 3,793元\n"
            "本期應繳總額 11,274元\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.total_amount == 11274

    def test_total_amount_falls_back_to_generic_label(self):
        """Bills with only 應繳總額 (no 本期 prefix) still resolve via fallback."""
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年04月份帳單\n"
            "繳費截止日：115/04/24\n"
            "應繳總額：NT$ 8,560\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.total_amount == 8560

    def test_total_amount_three_char_suffix(self):
        """本期應繳總金額 (3-char 總金額 suffix) must be recognized."""
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年04月份帳單\n"
            "繳費截止日：115/04/24\n"
            "本期應繳總金額：NT$ 26,920\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.total_amount == 26920

    def test_total_amount_fallback_skips_previous_period(self):
        """Fallback label must skip 前期應繳總額 and pick the bare 應繳總額.

        When no 本期應繳 label exists, the generic regex must not match the
        embedded 應繳總額 inside 前期應繳總額 (negative lookbehind on 前期).
        """
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年04月份帳單\n"
            "繳費截止日：115/04/24\n"
            "前期應繳總額 3,793元\n"
            "應繳總額：NT$ 11,274\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.total_amount == 11274

    def test_extracts_tabular_billing_month(self):
        """帳單年月 header + ROC short format 115/04 on data row."""
        parser = _make_parser()
        text = (
            "台北富邦銀行 信用卡帳單\n"
            "帳單年月 信用額度\n"
            "115/04 200,000\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 100\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])
        assert result.billing_month == "2026-04"

    def test_tabular_billing_month_not_confused_by_disclaimer(self):
        """Page 2 disclaimer '115年02月' must not override tabular billing month."""
        parser = _make_parser()
        page1_text = (
            "台北富邦銀行 信用卡帳單\n"
            "帳單年月 信用額度\n"
            "115/04 200,000\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 100\n"
        )
        page2_text = "適用於115年02月份至115年04月份帳單。\n"
        page1 = make_mock_page(page1_text)
        page2 = make_mock_page(page2_text)

        result = parse_fixture_result(parser, [page1, page2])
        assert result.billing_month == "2026-04"

    def test_tabular_billing_month_overrides_prior_gregorian_notice(self):
        parser = _make_parser()
        page = make_mock_page(
            "本行服務通知：2026年10月起調整權益。\n"
            "帳單年月 信用額度\n115/11 200,000\n"
            "繳費截止日：2026/12/24\n本期應繳總額：NT$ 100\n"
        )

        assert parse_fixture_result(parser, [page]).billing_month == "2026-11"

    def test_identical_notice_does_not_collapse_tabular_billing_months(self):
        parser = _make_parser()
        billing_months = []

        for month in (9, 10, 11):
            page = make_mock_page(
                "本行服務通知：2026年10月起調整權益。\n"
                "帳單年月 信用額度\n"
                f"115/{month:02d} 200,000\n"
                "繳費截止日：2026/12/24\n本期應繳總額：NT$ 100\n"
            )
            billing_months.append(parse_fixture_result(parser, [page]).billing_month)

        assert billing_months == ["2026-09", "2026-10", "2026-11"]

    @pytest.mark.parametrize("month", ["00", "13"])
    def test_invalid_tabular_month_falls_back_to_generic_billing_month(self, month):
        parser = _make_parser()
        page = make_mock_page(
            "本行服務通知：2026年10月起調整權益。\n"
            "帳單年月 信用額度\n"
            f"115/{month} 200,000\n"
            "繳費截止日：2026/12/24\n本期應繳總額：NT$ 100\n"
        )

        assert parse_fixture_result(parser, [page]).billing_month == "2026-10"

    def test_tabular_billing_month_on_page_two_overrides_page_one_notice(self):
        parser = _make_parser()
        page1 = make_mock_page(
            "台北富邦銀行 信用卡帳單\n"
            "本行服務通知：2026年10月起調整權益。\n"
            "繳費截止日：2026/12/24\n"
            "本期應繳總額：NT$ 100\n"
        )
        page2 = make_mock_page("帳單年月 信用額度\n115/11 200,000\n")

        result = parse_fixture_result(parser, [page1, page2])

        assert result.billing_month == "2026-11"


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [FUBON_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_from_table(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(FUBON_TRANSACTION_ROWS)

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 3
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 680
        assert txns[0].trans_date == date(2026, 3, 5)
        assert txns[0].posting_date == date(2026, 3, 7)
        assert txns[0].card_last4 == "8899"

    def test_handles_comma_in_amount(self):
        parser = _make_parser()
        pages = self._make_pages_with_table([FUBON_TRANSACTION_ROWS[2]])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 1
        assert txns[0].amount == 1250

    def test_returns_empty_for_no_tables(self):
        parser = _make_parser()
        page = make_mock_page("no table content")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert txns == ()

    def test_skips_malformed_rows(self, caplog):
        parser = _make_parser()
        bad_row = ["03/01", "", "", "", "not-a-number"]
        pages = self._make_pages_with_table([bad_row])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 0
        assert "跳過" in caplog.text or "warning" in caplog.text.lower()

    def test_text_line_extraction(self):
        parser = _make_parser()
        text = "2026/03/05  2026/03/07  全聯福利中心  680\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].trans_date == date(2026, 3, 5)
        assert txns[0].posting_date == date(2026, 3, 7)
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 680

    def test_text_line_extraction_simple_format(self):
        parser = _make_parser()
        text = "2026/03/05  全聯福利中心  680\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].trans_date == date(2026, 3, 5)
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 680

    def test_simple_format_multi_page_all_captured(self):
        """Multi-page bill with simple-format text: all pages must be captured."""
        parser = _make_parser()
        page1 = make_mock_page("2026/03/05  全聯福利中心  680\n")
        page2 = make_mock_page("2026/03/10  台灣大哥大  499\n")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page1, page2]), 2026, 3
        )

        assert len(txns) == 2
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 680
        assert txns[1].merchant == "台灣大哥大"
        assert txns[1].amount == 499

    def test_fubon_real_format_transactions(self):
        """Real FUBON: ROC_DATE MERCHANT ROC_DATE TWD AMOUNT with card header."""
        parser = _make_parser()
        page = make_mock_page(FUBON_REAL_PAGE1_TEXT)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 8
        assert txns[0].merchant == "自動扣繳"
        assert txns[0].amount == -3793
        assert txns[0].card_last4 is None
        assert txns[1].trans_date == date(2026, 3, 8)
        assert txns[1].merchant == "好市多台中店"
        assert txns[1].posting_date == date(2026, 3, 9)
        assert txns[1].amount == 3098
        assert txns[1].card_last4 == "5273"

    def test_fubon_real_format_non_padded_dates(self):
        """Non-zero-padded ROC dates like 115/3/8 should be parsed."""
        parser = _make_parser()
        text = "115/3/8 全聯福利中心 115/3/9 TWD 680\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].trans_date == date(2026, 3, 8)
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].posting_date == date(2026, 3, 9)
        assert txns[0].amount == 680

    def test_fubon_real_format_installment_merchant(self):
        """Installment extracted to fields, cleaned from merchant."""
        parser = _make_parser()
        text = "115/03/31 富邦產物保險股份有限公司 (01/06期) 115/04/02 TWD 2,362\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].merchant == "富邦產物保險股份有限公司"
        assert txns[0].amount == 2362
        assert txns[0].installment_current == 1
        assert txns[0].installment_total == 6

    def test_card_header_propagates_to_transactions(self):
        """Card header '末４碼NNNN' propagates card_last4 to subsequent transactions."""
        parser = _make_parser()
        text = (
            "MASTER鈦金正卡末４碼5273\n"
            "115/03/08 好市多台中店 115/03/09 TWD 3,098\n"
            "115/03/14 全聯福利中心 115/03/16 TWD 100\n"
        )
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 2
        assert txns[0].card_last4 == "5273"
        assert txns[1].card_last4 == "5273"

    def test_card_header_switches_between_cards(self):
        """Multiple card headers: card_last4 switches when a new header appears."""
        parser = _make_parser()
        text = (
            "MASTER鈦金正卡末４碼5273\n"
            "115/03/08 好市多台中店 115/03/09 TWD 3,098\n"
            "VISA白金卡末4碼1234\n"
            "115/03/14 全聯福利中心 115/03/16 TWD 100\n"
        )
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 2
        assert txns[0].card_last4 == "5273"
        assert txns[1].card_last4 == "1234"

    def test_no_card_header_means_none(self):
        """Without card header, card_last4 should be None."""
        parser = _make_parser()
        text = "115/03/08 好市多台中店 115/03/09 TWD 3,098\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].card_last4 is None

    def test_installment_not_present(self):
        """Normal transaction without installment: fields are None."""
        parser = _make_parser()
        text = "115/03/08 好市多台中店 115/03/09 TWD 3,098\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].installment_current is None
        assert txns[0].installment_total is None

    def test_installment_multi_digit(self):
        """Multi-digit installment: (12/24期)."""
        parser = _make_parser()
        text = "115/03/31 大型家電 (12/24期) 115/04/02 TWD 5,000\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].merchant == "大型家電"
        assert txns[0].installment_current == 12
        assert txns[0].installment_total == 24

    def test_fubon_payment_row_parse_yields_transaction_with_payment_kind(self):
        parser = _make_parser()
        page1 = make_mock_page(FUBON_REAL_PAGE1_TEXT)
        page2 = make_mock_page(FUBON_REAL_PAGE2_TEXT)

        result = parse_fixture_result(parser, cast(list[StatementPage], [page1, page2]))
        payments = [
            txn
            for txn in result.transactions
            if classify_transaction(result.bank_code, txn.merchant, txn.amount)
            is TransactionKind.PAYMENT
        ]
        assert len(payments) == 1
        assert payments[0].merchant == "自動扣繳"
        assert payments[0].amount == -3793
        assert result.unmatched_row_count == 0

    def test_fubon_unrecognized_negative_row_stays_unmatched(self, caplog):
        parser = _make_parser()
        text = (
            "MASTER鈦金正卡末４碼5273\n"
            "115/03/08 好市多台中店 115/03/09 TWD 100\n"
            "115/03/25 紅利折抵 115/03/26 -100\n"
        )
        page = make_mock_page(FUBON_FIRST_PAGE_TEXT + text)
        result = parse_fixture_result(parser, cast(list[StatementPage], [page]))

        assert len(result.transactions) == 1
        assert result.unmatched_row_count == 1
        assert "未標示退款的負數列" in caplog.text
        assert "紅利折抵" not in caplog.text
        assert "-100" not in caplog.text

    def test_fubon_real_layout_spending_sum_unchanged_when_payment_row_kept(self):
        parser = _make_parser()
        page1 = make_mock_page(FUBON_REAL_PAGE1_TEXT)
        page2 = make_mock_page(FUBON_REAL_PAGE2_TEXT)
        pages_with_payment = cast(list[StatementPage], [page1, page2])

        without_payment_text = FUBON_REAL_PAGE1_TEXT.replace(
            "115/03/25 自動扣繳 115/03/26 -3,793\n", ""
        )
        pages_without_payment = cast(
            list[StatementPage],
            [make_mock_page(without_payment_text), page2],
        )

        def spending_total(result_pages: list[StatementPage]) -> int:
            result = parse_fixture_result(parser, result_pages)
            return sum(
                item.amount
                for item in result.transactions
                if classify_transaction(result.bank_code, item.merchant, item.amount)
                is TransactionKind.SPENDING
            )

        assert spending_total(pages_with_payment) == spending_total(
            pages_without_payment
        )

    @pytest.mark.parametrize(
        ("text", "expected_amount"),
        [
            ("114/09/03 富邦momo-EC (退貨) 114/09/04 TWD -21\n", -21),
            ("114/11/29 好市多台中店 (退貨) 114/12/01 TWD -259\n", -259),
        ],
    )
    def test_fubon_return_rows_are_preserved_as_negative_transactions(
        self, text, expected_amount
    ):
        parser = _make_parser()
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2025, 9
        )

        assert len(txns) == 1
        assert txns[0].amount == expected_amount
        assert txns[0].merchant.endswith("(退貨)")

    def test_positive_printed_amount_with_return_marker_is_normalized_negative(self):
        parser = _make_parser()
        page = make_mock_page("114/09/03 富邦momo-EC (退貨) 114/09/04 TWD 21\n")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2025, 9
        )

        assert len(txns) == 1
        assert txns[0].amount == -21


# -- can_parse tests --


class TestCanParse:
    def test_returns_true_for_fubon(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(FUBON_FIRST_PAGE_TEXT)
        assert parser.can_parse(make_statement_pages(mock_page)) is True

    def test_returns_false_for_non_fubon(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(FUBON_NON_FUBON_PAGE_TEXT)
        assert parser.can_parse(make_statement_pages(mock_page)) is False

    def test_returns_false_on_corrupt_pdf(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page("")
        mock_page.text.side_effect = Exception("page read failure")
        assert parser.can_parse(make_statement_pages(mock_page)) is False

    def test_returns_true_when_keyword_on_page2(self, tmp_path):
        """Real FUBON PDFs sometimes lack '信用卡' on page 1."""
        parser = _make_parser()

        page1_text = "台北富邦銀行\n帳單年月 信用額度\n115/04"
        page2_text = "信用卡消費明細\n03/15 星巴克 200"

        pages = make_statement_pages(
            make_mock_page(page1_text), make_mock_page(page2_text)
        )
        assert parser.can_parse(pages) is True

    def test_returns_false_for_empty_pdf(self, tmp_path):
        parser = _make_parser()

        assert parser.can_parse(make_statement_pages()) is False


# -- parse full flow test --


class TestParse:
    def test_returns_complete_parse_result(self, tmp_path):
        parser = _make_parser()

        table = [FUBON_TABLE_HEADER_ROW, *FUBON_TRANSACTION_ROWS]
        mock_page = make_mock_page(FUBON_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "FUBON"
        assert result.billing_month == FUBON_EXPECTED_BILLING_MONTH
        assert result.total_amount == FUBON_EXPECTED_TOTAL_AMOUNT
        assert result.due_date == FUBON_EXPECTED_DUE_DATE
        assert result.min_payment is None
        assert len(result.transactions) == 3


class TestMinPayment:
    """Tests for min_payment extraction from FUBON summary block (#215)."""

    _SUMMARY_HEADER = (
        "前期應繳總額 - 繳(退)金額 - 本期調整金額 + 本期新增"
        " = 本期應繳總額(註三) 最低應繳金額 結帳日循環信用本金(註二)"
    )

    def _parse_with_text(self, tmp_path, text: str):
        parser = _make_parser()
        table = [FUBON_TABLE_HEADER_ROW, *FUBON_TRANSACTION_ROWS]
        mock_page = make_mock_page(text, tables=[table])

        return parser.parse(make_statement_pages(mock_page))

    def test_extracts_min_payment_when_fifth_value_matches_total_amount(self, tmp_path):
        text = (
            "台北富邦銀行\n"
            "信用卡帳單\n"
            "帳單月份：2026年04月\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 11,274\n"
            f"{self._SUMMARY_HEADER}\n"
            "3,793 3,793 0 11,274 11,274 1,128 0\n"
        )

        result = self._parse_with_text(tmp_path, text)

        assert result.total_amount == 11274
        assert result.min_payment == 1128

    def test_returns_none_when_fifth_value_mismatches_total_amount(self, tmp_path):
        text = (
            "台北富邦銀行\n"
            "信用卡帳單\n"
            "帳單月份：2026年04月\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 11,274\n"
            f"{self._SUMMARY_HEADER}\n"
            "3,793 3,793 0 11,274 10,000 1,128 0\n"
        )

        result = self._parse_with_text(tmp_path, text)

        assert result.total_amount == 11274
        assert result.min_payment is None

    def test_returns_none_when_value_line_missing(self, tmp_path):
        text = (
            "台北富邦銀行\n"
            "信用卡帳單\n"
            "帳單月份：2026年04月\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 11,274\n"
            f"{self._SUMMARY_HEADER}\n"
        )

        result = self._parse_with_text(tmp_path, text)

        assert result.total_amount == 11274
        assert result.min_payment is None

    def test_returns_none_when_fewer_than_six_numbers(self, tmp_path):
        text = (
            "台北富邦銀行\n"
            "信用卡帳單\n"
            "帳單月份：2026年04月\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 11,274\n"
            f"{self._SUMMARY_HEADER}\n"
            "3,793 3,793 0 11,274 11,274\n"
        )

        result = self._parse_with_text(tmp_path, text)

        assert result.total_amount == 11274
        assert result.min_payment is None

    def test_returns_none_when_no_header(self, tmp_path):
        result = self._parse_with_text(tmp_path, FUBON_FIRST_PAGE_TEXT)

        assert result.total_amount == FUBON_EXPECTED_TOTAL_AMOUNT
        assert result.min_payment is None
