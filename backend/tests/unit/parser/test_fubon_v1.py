"""FubonV1Parser unit tests.

Tests public parse/can_parse paths and summary/transaction extraction behavior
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


# -- can_parse / identification tests --


class TestCanParse:
    def test_can_parse_identifies_and_rejects_statements(self):
        parser = _make_parser()
        single_cases = [
            ("fubon", FUBON_FIRST_PAGE_TEXT, True),
            ("non_fubon", FUBON_NON_FUBON_PAGE_TEXT, False),
            ("empty_text", "", False),
            ("partial_match", "台北富邦 一般服務", False),
        ]
        for label, text, expected in single_cases:
            actual = parser.can_parse(make_statement_pages(make_mock_page(text)))
            assert actual is expected, (
                f"case {label!r}: expected {expected}, got {actual}"
            )

        # Real FUBON PDFs sometimes lack '信用卡' on page 1.
        multi_pages = make_statement_pages(
            make_mock_page("台北富邦銀行\n帳單年月 信用額度\n115/04"),
            make_mock_page("信用卡消費明細\n03/15 星巴克 200"),
        )
        assert parser.can_parse(multi_pages) is True

    def test_can_parse_handles_empty_and_corrupt_pages(self):
        parser = _make_parser()

        assert parser.can_parse(make_statement_pages()) is False

        mock_page = make_mock_page("")
        mock_page.text.side_effect = Exception("page read failure")
        assert parser.can_parse(make_statement_pages(mock_page)) is False


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_standard_roc_and_real_pdf_summaries(self):
        parser = _make_parser()

        std = parse_fixture_result(parser, [make_mock_page(FUBON_FIRST_PAGE_TEXT)])
        assert std.billing_month == FUBON_EXPECTED_BILLING_MONTH
        assert std.total_amount == FUBON_EXPECTED_TOTAL_AMOUNT
        assert std.due_date == FUBON_EXPECTED_DUE_DATE

        roc_text = (
            "台北富邦銀行 信用卡帳單\n"
            "115年03月份帳單\n"
            "繳費截止日：115/04/15\n"
            "本期應繳總額：NT$ 9,200\n"
        )
        roc = parse_fixture_result(parser, [make_mock_page(roc_text)])
        assert roc.billing_month == "2026-03"
        assert roc.total_amount == 9200
        assert roc.due_date == date(2026, 4, 15)

        real = parse_fixture_result(
            parser,
            [
                make_mock_page(FUBON_REAL_PAGE1_TEXT),
                make_mock_page(FUBON_REAL_PAGE2_TEXT),
            ],
        )
        assert real.billing_month == EXPECTED_FUBON_REAL_BILLING_MONTH
        assert real.total_amount == EXPECTED_FUBON_REAL_TOTAL_AMOUNT
        assert real.due_date == EXPECTED_FUBON_REAL_DUE_DATE

    def test_raises_on_missing_summary_fields(self):
        parser = _make_parser()
        missing_month_text = (
            "台北富邦銀行 信用卡帳單\n繳費截止日：2026/04/15\n本期應繳總額：NT$ 100\n"
        )
        cases = [
            ("missing_due_date", FUBON_SUMMARY_MISSING_DUE_DATE_TEXT, "繳費截止日"),
            ("missing_total", FUBON_SUMMARY_MISSING_TOTAL_TEXT, "應繳總額"),
            ("missing_billing_month", missing_month_text, "帳單月份"),
        ]
        for label, text, match in cases:
            with pytest.raises(ParseError, match=match):
                parse_fixture_result(parser, [make_mock_page(text)])
            assert label

    def test_extracts_due_date_label_variants(self):
        parser = _make_parser()
        cases = [
            ("payment_deadline_no_colon", "繳款期限 115/04/24"),
            ("payment_deadline_colon", "繳款期限：115/04/24"),
            ("due_date_no_colon", "繳款截止日 2026/04/24"),
        ]
        for label, due_line in cases:
            text = (
                "台北富邦銀行 信用卡帳單\n"
                "115年04月份帳單\n"
                f"{due_line}\n"
                "本期應繳總額：NT$ 100\n"
            )
            result = parse_fixture_result(parser, [make_mock_page(text)])
            assert result.due_date == date(2026, 4, 24), (
                f"case {label!r}: {result.due_date}"
            )

    def test_extracts_total_amount_label_variants(self):
        parser = _make_parser()
        cases = [
            ("yuan_suffix", "本期應繳總額 11,274元\n", 11274),
            (
                "prefers_current_over_previous",
                "前期應繳總額 3,793元\n本期應繳總額 11,274元\n",
                11274,
            ),
            ("generic_fallback", "應繳總額：NT$ 8,560\n", 8560),
            ("three_char_suffix", "本期應繳總金額：NT$ 26,920\n", 26920),
            (
                "fallback_skips_previous_period",
                "前期應繳總額 3,793元\n應繳總額：NT$ 11,274\n",
                11274,
            ),
        ]
        for label, amount_block, expected in cases:
            text = (
                "台北富邦銀行 信用卡帳單\n"
                "115年04月份帳單\n"
                "繳費截止日：115/04/24\n"
                f"{amount_block}"
            )
            result = parse_fixture_result(parser, [make_mock_page(text)])
            assert result.total_amount == expected, (
                f"case {label!r}: got {result.total_amount}"
            )

    def test_extracts_tabular_billing_month_and_fallbacks(self):
        parser = _make_parser()

        basic_page1 = (
            "台北富邦銀行 信用卡帳單\n"
            "帳單年月 信用額度\n"
            "115/04 200,000\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 100\n"
        )
        assert (
            parse_fixture_result(parser, [make_mock_page(basic_page1)]).billing_month
            == "2026-04"
        )

        # Page 2 disclaimer '115年02月' must not override tabular billing month.
        disclaimer_res = parse_fixture_result(
            parser,
            [
                make_mock_page(basic_page1),
                make_mock_page("適用於115年02月份至115年04月份帳單。\n"),
            ],
        )
        assert disclaimer_res.billing_month == "2026-04"

        # Overrides prior Gregorian notice across distinct months.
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

        # Invalid tabular months fall back to generic Gregorian billing month.
        for bad_month in ("00", "13"):
            page = make_mock_page(
                "本行服務通知：2026年10月起調整權益。\n"
                "帳單年月 信用額度\n"
                f"115/{bad_month} 200,000\n"
                "繳費截止日：2026/12/24\n本期應繳總額：NT$ 100\n"
            )
            actual = parse_fixture_result(parser, [page]).billing_month
            assert actual == "2026-10", f"bad_month={bad_month!r}: got {actual}"

        # Tabular billing month on page 2 overrides page 1 notice.
        page1 = make_mock_page(
            "台北富邦銀行 信用卡帳單\n"
            "本行服務通知：2026年10月起調整權益。\n"
            "繳費截止日：2026/12/24\n"
            "本期應繳總額：NT$ 100\n"
        )
        page2 = make_mock_page("帳單年月 信用額度\n115/11 200,000\n")
        assert parse_fixture_result(parser, [page1, page2]).billing_month == "2026-11"


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [FUBON_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_table_extraction_and_empty_pages(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser, self._make_pages_with_table(FUBON_TRANSACTION_ROWS), 2026, 3
        )
        assert len(txns) == 3
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 680
        assert txns[0].trans_date == date(2026, 3, 5)
        assert txns[0].posting_date == date(2026, 3, 7)
        assert txns[0].card_last4 == "8899"

        comma_txns = parse_fixture_transactions(
            parser, self._make_pages_with_table([FUBON_TRANSACTION_ROWS[2]]), 2026, 3
        )
        assert len(comma_txns) == 1
        assert comma_txns[0].amount == 1250

        empty_txns = parse_fixture_transactions(
            parser,
            cast(list[StatementPage], [make_mock_page("no table content")]),
            2026,
            3,
        )
        assert empty_txns == ()

    def test_skips_malformed_rows(self, caplog):
        parser = _make_parser()
        bad_row = ["03/01", "", "", "", "not-a-number"]
        pages = self._make_pages_with_table([bad_row])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 0
        assert "跳過" in caplog.text or "warning" in caplog.text.lower()

    def test_legacy_text_line_formats_single_and_multi_page(self):
        parser = _make_parser()

        full_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [make_mock_page("2026/03/05  2026/03/07  全聯福利中心  680\n")],
            ),
            2026,
            3,
        )
        assert len(full_txns) == 1
        assert full_txns[0].trans_date == date(2026, 3, 5)
        assert full_txns[0].posting_date == date(2026, 3, 7)
        assert full_txns[0].merchant == "全聯福利中心"
        assert full_txns[0].amount == 680

        simple_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage], [make_mock_page("2026/03/05  全聯福利中心  680\n")]
            ),
            2026,
            3,
        )
        assert len(simple_txns) == 1
        assert simple_txns[0].trans_date == date(2026, 3, 5)
        assert simple_txns[0].merchant == "全聯福利中心"
        assert simple_txns[0].amount == 680

        multi_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page("2026/03/05  全聯福利中心  680\n"),
                    make_mock_page("2026/03/10  台灣大哥大  499\n"),
                ],
            ),
            2026,
            3,
        )
        assert [(t.merchant, t.amount) for t in multi_txns] == [
            ("全聯福利中心", 680),
            ("台灣大哥大", 499),
        ]

    def test_fubon_real_format_transactions_and_non_padded_dates(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser,
            cast(list[StatementPage], [make_mock_page(FUBON_REAL_PAGE1_TEXT)]),
            2026,
            3,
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

        non_padded = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [make_mock_page("115/3/8 全聯福利中心 115/3/9 TWD 680\n")],
            ),
            2026,
            3,
        )
        assert len(non_padded) == 1
        assert non_padded[0].trans_date == date(2026, 3, 8)
        assert non_padded[0].merchant == "全聯福利中心"
        assert non_padded[0].posting_date == date(2026, 3, 9)
        assert non_padded[0].amount == 680

    def test_card_header_tracking_and_absence(self):
        parser = _make_parser()
        cases = [
            (
                "propagates_single_card",
                "MASTER鈦金正卡末４碼5273\n"
                "115/03/08 好市多台中店 115/03/09 TWD 3,098\n"
                "115/03/14 全聯福利中心 115/03/16 TWD 100\n",
                ["5273", "5273"],
            ),
            (
                "switches_between_cards",
                "MASTER鈦金正卡末４碼5273\n"
                "115/03/08 好市多台中店 115/03/09 TWD 3,098\n"
                "VISA白金卡末4碼1234\n"
                "115/03/14 全聯福利中心 115/03/16 TWD 100\n",
                ["5273", "1234"],
            ),
            (
                "no_card_header",
                "115/03/08 好市多台中店 115/03/09 TWD 3,098\n",
                [None],
            ),
        ]
        for label, text, expected_cards in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(text)]), 2026, 3
            )
            assert [t.card_last4 for t in txns] == expected_cards, f"case {label!r}"

    def test_installment_extraction_variants(self):
        parser = _make_parser()
        cases = [
            (
                "single_digit",
                "115/03/31 富邦產物保險股份有限公司 (01/06期) 115/04/02 TWD 2,362\n",
                "富邦產物保險股份有限公司",
                2362,
                1,
                6,
            ),
            (
                "multi_digit",
                "115/03/31 大型家電 (12/24期) 115/04/02 TWD 5,000\n",
                "大型家電",
                5000,
                12,
                24,
            ),
            (
                "not_present",
                "115/03/08 好市多台中店 115/03/09 TWD 3,098\n",
                "好市多台中店",
                3098,
                None,
                None,
            ),
        ]
        for label, text, merchant, amount, cur, total in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(text)]), 2026, 3
            )
            assert len(txns) == 1, f"case {label!r}"
            assert txns[0].merchant == merchant, f"case {label!r}: merchant"
            assert txns[0].amount == amount, f"case {label!r}: amount"
            assert txns[0].installment_current == cur, f"case {label!r}: current"
            assert txns[0].installment_total == total, f"case {label!r}: total"

    def test_payment_rows_and_spending_sum_invariance(self):
        parser = _make_parser()
        page1 = make_mock_page(FUBON_REAL_PAGE1_TEXT)
        page2 = make_mock_page(FUBON_REAL_PAGE2_TEXT)
        pages_with_payment = cast(list[StatementPage], [page1, page2])

        result = parse_fixture_result(parser, pages_with_payment)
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

        without_payment_text = FUBON_REAL_PAGE1_TEXT.replace(
            "115/03/25 自動扣繳 115/03/26 -3,793\n", ""
        )
        pages_without_payment = cast(
            list[StatementPage],
            [make_mock_page(without_payment_text), page2],
        )

        def spending_total(result_pages: list[StatementPage]) -> int:
            parsed = parse_fixture_result(parser, result_pages)
            return sum(
                item.amount
                for item in parsed.transactions
                if classify_transaction(parsed.bank_code, item.merchant, item.amount)
                is TransactionKind.SPENDING
            )

        assert spending_total(pages_with_payment) == spending_total(
            pages_without_payment
        )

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

    def test_fubon_return_rows_normalized_to_negative(self):
        parser = _make_parser()
        cases = [
            ("negative_momo", "114/09/03 富邦momo-EC (退貨) 114/09/04 TWD -21\n", -21),
            (
                "negative_costco",
                "114/11/29 好市多台中店 (退貨) 114/12/01 TWD -259\n",
                -259,
            ),
            (
                "positive_printed",
                "114/09/03 富邦momo-EC (退貨) 114/09/04 TWD 21\n",
                -21,
            ),
        ]
        for label, text, expected_amount in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(text)]), 2025, 9
            )
            assert len(txns) == 1, f"case {label!r}"
            assert txns[0].amount == expected_amount, f"case {label!r}: amount"
            assert txns[0].merchant.endswith("(退貨)"), f"case {label!r}: merchant"


# -- parse full flow test --


class TestParse:
    def test_returns_complete_parse_result(self):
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

    def _parse_with_text(self, text: str):
        parser = _make_parser()
        table = [FUBON_TABLE_HEADER_ROW, *FUBON_TRANSACTION_ROWS]
        mock_page = make_mock_page(text, tables=[table])
        return parser.parse(make_statement_pages(mock_page))

    def test_extracts_min_payment_when_fifth_value_matches_total_amount(self):
        text = (
            "台北富邦銀行\n"
            "信用卡帳單\n"
            "帳單月份：2026年04月\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 11,274\n"
            f"{self._SUMMARY_HEADER}\n"
            "3,793 3,793 0 11,274 11,274 1,128 0\n"
        )

        result = self._parse_with_text(text)

        assert result.total_amount == 11274
        assert result.min_payment == 1128

    def test_returns_none_for_invalid_or_missing_min_payment_summary(self):
        base = (
            "台北富邦銀行\n"
            "信用卡帳單\n"
            "帳單月份：2026年04月\n"
            "繳費截止日：2026/04/24\n"
            "本期應繳總額：NT$ 11,274\n"
            f"{self._SUMMARY_HEADER}\n"
        )
        cases = [
            (
                "fifth_value_mismatch",
                base + "3,793 3,793 0 11,274 10,000 1,128 0\n",
                11274,
            ),
            ("value_line_missing", base, 11274),
            ("fewer_than_six_numbers", base + "3,793 3,793 0 11,274 11,274\n", 11274),
            ("no_header", FUBON_FIRST_PAGE_TEXT, FUBON_EXPECTED_TOTAL_AMOUNT),
        ]
        for label, text, expected_total in cases:
            result = self._parse_with_text(text)
            assert result.total_amount == expected_total, f"case {label!r}: total"
            assert result.min_payment is None, f"case {label!r}: min_payment"
