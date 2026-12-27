"""UbotV1Parser unit tests.

Tests public parse/can_parse paths and summary/transaction extraction behavior
using text fixtures, not real PDFs.
"""

import logging
from datetime import date
from typing import cast

import pytest

from ccas.parser.base import ParseError
from ccas.parser.pages import StatementPage

from .conftest import (
    EXPECTED_UBOT_BILLING_MONTH,
    EXPECTED_UBOT_DUE_DATE,
    EXPECTED_UBOT_REAL_BILLING_MONTH,
    EXPECTED_UBOT_REAL_DUE_DATE,
    EXPECTED_UBOT_REAL_TOTAL_AMOUNT,
    EXPECTED_UBOT_TOTAL_AMOUNT,
    UBOT_FIRST_PAGE_TEXT,
    UBOT_NON_UBOT_PAGE_TEXT,
    UBOT_REAL_NOVEMBER_SUMMARY_TEXT,
    UBOT_REAL_SUMMARY_MISSING_MONTH_MARKER_TEXT,
    UBOT_REAL_SUMMARY_TEXT,
    UBOT_REAL_TRANSACTIONS_TEXT,
    UBOT_SUMMARY_MISSING_DUE_DATE_TEXT,
    UBOT_SUMMARY_MISSING_TOTAL_TEXT,
    UBOT_TABLE_HEADER_ROW,
    UBOT_TRANSACTION_ROWS,
    make_mock_page,
    make_statement_pages,
    parse_fixture_result,
    parse_fixture_transactions,
)


def _make_parser():
    """Import and instantiate UbotV1Parser (deferred import)."""
    from ccas.parser.banks.ubot_v1 import UbotV1Parser

    return UbotV1Parser()


def _parse_summary_text(parser, text: str):
    return parser.parse(make_statement_pages(make_mock_page(text)))


def _ubot_summary_with_body(body: str, *, total_amount: str | None = "6,530") -> str:
    summary = "聯邦銀行信用卡帳單\n2026年03月份帳單\n繳費截止日：2026/04/18\n"
    if total_amount is not None:
        summary += f"本期應繳總額：NT$ {total_amount}\n"
    return summary + body


# -- can_parse / identification tests --


class TestCanParse:
    def test_can_parse_identifies_and_rejects_statements(self):
        parser = _make_parser()
        cases = [
            ("ubot", UBOT_FIRST_PAGE_TEXT, True),
            ("non_ubot", UBOT_NON_UBOT_PAGE_TEXT, False),
            ("empty_text", "", False),
            ("partial_match", "聯邦銀行 一般服務", False),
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

        std = parse_fixture_result(parser, [make_mock_page(UBOT_FIRST_PAGE_TEXT)])
        assert std.billing_month == EXPECTED_UBOT_BILLING_MONTH
        assert std.total_amount == EXPECTED_UBOT_TOTAL_AMOUNT
        assert std.due_date == EXPECTED_UBOT_DUE_DATE

        roc_month_text = (
            "聯邦銀行 信用卡帳單\n"
            "115年03月份帳單\n"
            "繳費截止日：2026/04/18\n"
            "本期應繳總額：NT$ 6,530\n"
        )
        assert (
            parse_fixture_result(parser, [make_mock_page(roc_month_text)]).billing_month
            == "2026-03"
        )

        roc_due_text = (
            "聯邦銀行 信用卡帳單\n"
            "2026年03月份帳單\n"
            "繳費截止日：115/04/18\n"
            "本期應繳總額：NT$ 6,530\n"
        )
        assert parse_fixture_result(
            parser, [make_mock_page(roc_due_text)]
        ).due_date == date(2026, 4, 18)

    def test_raises_on_missing_summary_fields(self):
        parser = _make_parser()
        missing_month_text = (
            "聯邦銀行 信用卡帳單\n繳費截止日：2026/04/18\n本期應繳總額：NT$ 100\n"
        )
        cases = [
            ("missing_due_date", UBOT_SUMMARY_MISSING_DUE_DATE_TEXT, "繳費截止日"),
            ("missing_total", UBOT_SUMMARY_MISSING_TOTAL_TEXT, "應繳總額"),
            ("missing_billing_month", missing_month_text, "帳單月份"),
        ]
        for label, text, match in cases:
            with pytest.raises(ParseError, match=match):
                parse_fixture_result(parser, [make_mock_page(text)])
            assert label


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [UBOT_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_table_transactions_and_fallbacks(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser, self._make_pages_with_table(UBOT_TRANSACTION_ROWS), 2026, 3
        )
        assert len(txns) == 3
        assert txns[0].merchant == "7-ELEVEN"
        assert txns[0].amount == 120
        assert txns[0].trans_date == date(2026, 3, 5)
        assert txns[0].posting_date == date(2026, 3, 7)
        assert txns[0].card_last4 == "3456"

        comma_txns = parse_fixture_transactions(
            parser, self._make_pages_with_table([UBOT_TRANSACTION_ROWS[1]]), 2026, 3
        )
        assert len(comma_txns) == 1
        assert comma_txns[0].amount == 1850

        table1 = [UBOT_TABLE_HEADER_ROW, UBOT_TRANSACTION_ROWS[0]]
        table2 = [UBOT_TABLE_HEADER_ROW, UBOT_TRANSACTION_ROWS[1]]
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

        three_col = [["交易日", "交易說明", "金額"], ["03/05", "7-ELEVEN", "120"]]
        three_col_txns = parse_fixture_transactions(
            parser,
            cast(list[StatementPage], [make_mock_page("", tables=[three_col])]),
            2026,
            3,
        )
        assert len(three_col_txns) == 1
        assert three_col_txns[0].merchant == "7-ELEVEN"
        assert three_col_txns[0].amount == 120
        assert three_col_txns[0].posting_date is None
        assert three_col_txns[0].card_last4 is None

    def test_skips_non_txn_table_empty_and_malformed_rows(self, caplog):
        parser = _make_parser()

        for label, page in [
            ("no_tables", make_mock_page("no table content")),
            (
                "non_txn_table",
                make_mock_page(
                    "", tables=[[["帳戶資訊", "值"], ["帳號", "1234567890"]]]
                ),
            ),
        ]:
            assert (
                parse_fixture_transactions(
                    parser, cast(list[StatementPage], [page]), 2026, 3
                )
                == ()
            ), f"case {label!r}"

        bad_row = ["03/01", "", "", "", "not-a-number"]
        txns = parse_fixture_transactions(
            parser, self._make_pages_with_table([bad_row]), 2026, 3
        )
        assert len(txns) == 0
        assert "Skipping" in caplog.text or "warning" in caplog.text.lower()

    def test_text_line_extraction_fallbacks(self):
        parser = _make_parser()

        full_text = (
            "交易明細\n"
            "2026/03/05 2026/03/07 7-ELEVEN 120\n"
            "2026/03/12 2026/03/14 全聯福利中心 1850\n"
        )
        full_txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [make_mock_page(full_text)]), 2026, 3
        )
        assert len(full_txns) == 2
        assert full_txns[0].merchant == "7-ELEVEN"
        assert full_txns[0].amount == 120
        assert full_txns[0].posting_date == date(2026, 3, 7)

        simple_text = "2026/03/05 7-ELEVEN 120\n2026/03/12 全聯福利中心 1850\n"
        simple_txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [make_mock_page(simple_text)]), 2026, 3
        )
        assert len(simple_txns) == 2
        assert simple_txns[0].merchant == "7-ELEVEN"
        assert simple_txns[0].posting_date is None

    def test_cashback_rows_negated_across_all_legacy_paths(self):
        """Table and legacy text fallbacks must negate cashback/refund rows (R26)."""
        parser = _make_parser()
        cases = [
            ("full_text", make_mock_page("2026/03/05 2026/03/07 退款手續費 100\n")),
            ("simple_text", make_mock_page("2026/03/05 現金回饋入帳 100\n")),
            (
                "table_5col",
                make_mock_page(
                    "",
                    tables=[
                        [
                            ["交易日", "入帳日", "卡號末四碼", "交易說明", "金額"],
                            ["03/05", "03/07", "1234", "現金回饋入帳", "100"],
                        ]
                    ],
                ),
            ),
            (
                "table_3col",
                make_mock_page(
                    "",
                    tables=[
                        [["交易日", "交易說明", "金額"], ["03/05", "退款手續費", "100"]]
                    ],
                ),
            ),
        ]
        for label, page in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2026, 3
            )
            assert len(txns) == 1, f"case {label!r}: expected 1 txn"
            assert txns[0].amount == -100, (
                f"case {label!r}: expected -100, got {txns[0].amount}"
            )


# -- parse full flow test --


class TestParse:
    def test_parse_returns_complete_result(self):
        parser = _make_parser()

        table = [UBOT_TABLE_HEADER_ROW, *UBOT_TRANSACTION_ROWS]
        mock_page = make_mock_page(UBOT_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "UBOT"
        assert result.billing_month == EXPECTED_UBOT_BILLING_MONTH
        assert result.total_amount == EXPECTED_UBOT_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_UBOT_DUE_DATE
        assert len(result.transactions) == 3


# -- Real-format PDF tests (unlabeled grid layout) --


class TestTotalAmountMinimumDueGuard:
    """fallback 不得把『本期最低應繳金額』誤判為應繳總額（無優惠 anchor 時）。"""

    def test_minimum_due_guard_for_total_amount(self):
        parser = _make_parser()

        both = _parse_summary_text(
            parser,
            _ubot_summary_with_body(
                "本期最低應繳金額 1,000\n本期應繳總額：NT$ 8,500\n",
                total_amount=None,
            ),
        )
        assert both.total_amount == 8500

        with pytest.raises(ParseError, match="應繳總額"):
            _parse_summary_text(
                parser,
                _ubot_summary_with_body("本期最低應繳金額 1,000\n", total_amount=None),
            )

        plain = _parse_summary_text(
            parser,
            _ubot_summary_with_body("本期應繳總額：NT$ 6,530\n", total_amount=None),
        )
        assert plain.total_amount == 6530


class TestMinPayment:
    def test_extracts_min_payment_from_valid_header_rows(self):
        parser = _make_parser()
        cases = [
            ("standard", "9,860 9,410 3,500,000 優惠注意事項\n", "6,530", 9860, 9410),
            (
                "equal_to_total",
                "9,860 9,860 3,500,000 優惠注意事項\n",
                "6,530",
                9860,
                9860,
            ),
            (
                "numbers_line_above",
                "20,000\n9,860 9,410 3,500,000 優惠注意事項\n",
                None,
                9860,
                9410,
            ),
            (
                "single_number_above",
                "1,000\n9,860 9,410 3,500,000 優惠注意事項\n",
                None,
                9860,
                9410,
            ),
        ]
        for label, body, fallback_total, expected_total, expected_min in cases:
            result = _parse_summary_text(
                parser, _ubot_summary_with_body(body, total_amount=fallback_total)
            )
            assert result.min_payment == expected_min, f"case {label!r}: min_payment"
            if fallback_total is None:
                assert result.total_amount == expected_total, f"case {label!r}: total"

    def test_returns_none_for_invalid_or_missing_header_rows(self):
        parser = _make_parser()
        cases = [
            ("two_amounts_only", "9,860 9,410 優惠注意事項\n", "6,530"),
            ("missing_header_row", "沒有優惠列\n", "6,530"),
            ("single_amount", "9,860 優惠注意事項\n", "6,530"),
            ("greater_than_total", "9,860 9,861 3,500,000 優惠注意事項\n", "9,860"),
        ]
        for label, body, total_amount in cases:
            result = _parse_summary_text(
                parser, _ubot_summary_with_body(body, total_amount=total_amount)
            )
            assert result.min_payment is None, f"case {label!r}: expected None"

    def test_malformed_header_rows_without_fallback_total_raise(self):
        parser = _make_parser()
        cases = [
            ("extra_number", "9,860 9,410 3,500,000 1 優惠\n"),
            ("anchor_on_next_line", "9,860 9,410\n優惠注意事項\n"),
        ]
        for label, body in cases:
            with pytest.raises(ParseError, match="應繳總額"):
                _parse_summary_text(
                    parser, _ubot_summary_with_body(body, total_amount=None)
                )
            assert label

    def test_parse_with_greater_min_payment_keeps_quality_unchanged(self, caplog):
        parser = _make_parser()
        text = UBOT_REAL_SUMMARY_TEXT.replace(
            "6,850 6,850 4,000,000", "9,860 9,861 3,500,000", 1
        )
        caplog.set_level(logging.DEBUG, logger="ccas.parser.banks.ubot_v1")

        result = _parse_summary_text(parser, text)

        assert result.total_amount == 9860
        assert result.min_payment is None
        assert result.needs_review is False
        assert result.parse_confidence == 1.0
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "ccas.parser.banks.ubot_v1"
        ]
        assert (
            "UBOT header-row minimum payment ignored because it exceeds total"
            in messages
        )
        assert all(
            "9,860" not in message and "9,861" not in message for message in messages
        )


class TestRealPdfFormat:
    def test_real_summary_and_closing_date_variants(self):
        parser = _make_parser()

        nov = _parse_summary_text(parser, UBOT_REAL_NOVEMBER_SUMMARY_TEXT)
        assert nov.billing_month == "2026-11"
        assert nov.total_amount == 8350
        assert nov.due_date == date(2026, 12, 12)
        assert nov.closing_date == date(2026, 11, 27)
        assert nov.min_payment == 8350

        for label, text in [
            (
                "missing_rate_row",
                UBOT_REAL_NOVEMBER_SUMMARY_TEXT.replace("115/11/27 3.4% 起\n", ""),
            ),
            (
                "impossible_rate_row_date",
                UBOT_REAL_NOVEMBER_SUMMARY_TEXT.replace("115/11/27", "115/11/31"),
            ),
        ]:
            res = _parse_summary_text(parser, text)
            assert res.billing_month == "2026-11", label
            assert res.total_amount == 8350, label
            assert res.due_date == date(2026, 12, 12), label
            assert res.closing_date is None, label
            assert res.min_payment == 8350, label
            assert res.needs_review is False, label
            assert res.parse_confidence == 1.0, label

        dec_wrap_text = (
            UBOT_REAL_SUMMARY_TEXT.replace("以下為您01月份", "以下為您12月份", 1)
            .replace("115/02/11 已申請自動轉帳", "116/01/11 已申請自動轉帳", 1)
            .replace("115/01/27 2.1% 起\n", "", 1)
        )
        dec_wrap = _parse_summary_text(parser, dec_wrap_text)
        assert dec_wrap.billing_month == "2026-12"
        assert dec_wrap.total_amount == EXPECTED_UBOT_REAL_TOTAL_AMOUNT
        assert dec_wrap.due_date == date(2027, 1, 11)
        assert dec_wrap.closing_date is None
        assert dec_wrap.min_payment == 6850

        real = parse_fixture_result(parser, [make_mock_page(UBOT_REAL_SUMMARY_TEXT)])
        assert real.billing_month == EXPECTED_UBOT_REAL_BILLING_MONTH
        assert real.total_amount == EXPECTED_UBOT_REAL_TOTAL_AMOUNT
        assert real.due_date == EXPECTED_UBOT_REAL_DUE_DATE

    def test_degrades_to_rate_row_year_when_month_marker_missing(self, caplog):
        """缺少月份 marker 時從利率列取得帳單年份；四位數西元利率列不應作為錨點。"""
        parser = _make_parser()
        page = make_mock_page(UBOT_REAL_SUMMARY_MISSING_MONTH_MARKER_TEXT)

        with caplog.at_level(logging.WARNING):
            result = parse_fixture_result(parser, [page])

        assert result.billing_month == "2026-01"
        assert result.total_amount == EXPECTED_UBOT_REAL_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_UBOT_REAL_DUE_DATE
        assert "marker" in caplog.text.lower() or "月份" in caplog.text

        four_digit_text = UBOT_REAL_SUMMARY_MISSING_MONTH_MARKER_TEXT.replace(
            "115/01/27", "2026/01/27"
        )
        with pytest.raises(ParseError, match="帳單月份"):
            _parse_summary_text(parser, four_digit_text)

    def test_real_transaction_line_variants(self):
        parser = _make_parser()
        cases = [
            (
                "local",
                "12/30 12/26 某保險公司 ＸＸＸＸＸＸＸＸＸＸＸ TW 12,152\n",
                2026,
                12,
                12152,
                date(2026, 12, 30),
                None,
            ),
            (
                "cross_year_dec_in_mar",
                "12/30 12/26 某保險公司 ＸＸＸＸＸＸＸＸＸＸＸ TW 12,152\n",
                2026,
                3,
                12152,
                date(2025, 12, 30),
                None,
            ),
            (
                "foreign",
                "01/07 12/31 PRIME MEMBERSHIP MEGURO-KU JP 01/02 JPY 600.00 120\n",
                2026,
                3,
                120,
                None,
                None,
            ),
            (
                "mobile_payment",
                "+ 02/23 02/17 台灣大創百貨（股）南港ＬａＬａｐｏｒｔ TW 98\n",
                2026,
                3,
                98,
                None,
                None,
            ),
            (
                "negative_refund",
                "12/31 12/26 專案：想分調整某保險公司 ＸＸＸＸ -12,152\n",
                2026,
                3,
                -12152,
                None,
                None,
            ),
            (
                "card_header_tracking",
                "聯邦Ｍ悠遊鈦商卡 －正卡 8000\n"
                "12/30 12/26 某保險公司 ＸＸＸＸＸＸＸＸＸＸＸ TW 12,152\n",
                2026,
                3,
                12152,
                None,
                "8000",
            ),
        ]
        for (
            label,
            text,
            year,
            month,
            expected_amount,
            expected_date,
            expected_card,
        ) in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(text)]), year, month
            )
            assert len(txns) == 1, f"case {label!r}: expected 1 txn"
            assert txns[0].amount == expected_amount, f"case {label!r}: amount"
            if expected_date is not None:
                assert txns[0].trans_date == expected_date, (
                    f"case {label!r}: trans_date"
                )
            if expected_card is not None:
                assert txns[0].card_last4 == expected_card, (
                    f"case {label!r}: card_last4"
                )

    def test_full_mixed_transactions(self):
        parser = _make_parser()
        page = make_mock_page(UBOT_REAL_TRANSACTIONS_TEXT)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        # 退款列（-12152）保留為負數明細（R26）；其餘為分期、本地、外幣、行支等列。
        amounts = [t.amount for t in txns]
        assert {2603, 12152, -12152, 120, 98}.issubset(amounts)
