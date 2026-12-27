"""TaishinV1Parser unit tests.

Tests internal methods (_identify, _extract_summary, _extract_transactions)
using text fixtures, not real PDFs.
"""

import re
from datetime import date
from typing import cast

import pytest

from ccas.parser.base import ParseError
from ccas.parser.pages import StatementPage
from ccas.parser.transaction_rows import UNREADABLE_MERCHANT_PLACEHOLDER

from .conftest import (
    EXPECTED_TAISHIN_BILLING_MONTH,
    EXPECTED_TAISHIN_DUE_DATE,
    EXPECTED_TAISHIN_REAL_BILLING_MONTH,
    EXPECTED_TAISHIN_REAL_DUE_DATE,
    EXPECTED_TAISHIN_REAL_TOTAL_AMOUNT,
    EXPECTED_TAISHIN_TOTAL_AMOUNT,
    TAISHIN_FIRST_PAGE_TEXT,
    TAISHIN_NON_TAISHIN_PAGE_TEXT,
    TAISHIN_REAL_SUMMARY_TEXT,
    TAISHIN_REAL_TRANSACTIONS_TEXT,
    TAISHIN_SUMMARY_MISSING_DUE_DATE_TEXT,
    TAISHIN_SUMMARY_MISSING_TOTAL_TEXT,
    TAISHIN_TABLE_HEADER_ROW,
    TAISHIN_TRANSACTION_ROWS,
    make_mock_page,
    make_statement_pages,
    parse_fixture_result,
    parse_fixture_transactions,
)

_TAISHIN_REAL_TRANSACTION_ROW = re.compile(
    r"^\d{3,4}/\d{2}/\d{2}\s+\d{3,4}/\d{2}/\d{2}(?:\s|$)"
)
# In these fixtures, genuine merchant and city text is on dated rows; remaining
# nonempty lines are statement or transaction-table metadata.
_TAISHIN_REAL_FIXTURE_NON_TRANSACTION_LINES = tuple(
    line
    for fixture_text in (TAISHIN_REAL_SUMMARY_TEXT, TAISHIN_REAL_TRANSACTIONS_TEXT)
    for raw_line in fixture_text.splitlines()
    if (line := raw_line.strip()) and _TAISHIN_REAL_TRANSACTION_ROW.match(line) is None
)

_TAISHIN_NON_MERCHANT_TEST_LINES = (
    "本期累計應繳金額",
    "本期最低應繳金額",
    "上期應繳總額",
    "本期新增款項",
    "本期應繳總額",
    "上期帳單結帳日",
    "台新銀行",
    "信用卡帳單",
    "信用卡電子帳單",
    "Taishin Bank Credit Card Statement",
    "月份帳單",
    "帳務資訊",
    "帳 務 資 訊",
    "帳單結帳日",
    "繳款截止日",
    "繳費截止日",
    "已繳退款總額",
    "前期餘額",
    "循環信用利息",
)


def _make_parser():
    """Import and instantiate TaishinV1Parser (deferred import)."""
    from ccas.parser.banks.taishin_v1 import TaishinV1Parser

    return TaishinV1Parser()


def test_real_fixture_non_transaction_lines_are_not_merchant_text():
    parser = _make_parser()
    for position in ("before", "after"):
        for line in _TAISHIN_REAL_FIXTURE_NON_TRANSACTION_LINES:
            if position == "before":
                text = f"{line}\n114/10/01 114/10/01 100 TW\n"
                expected_merchant = UNREADABLE_MERCHANT_PLACEHOLDER
            else:
                text = f"商家A\n114/10/01 114/10/01 100 TW\n{line}\n"
                expected_merchant = "商家A"
            page = make_mock_page(text)

            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 3
            )

            assert len(txns) == 1, f"case {position}/{line!r}: expected 1 txn"
            assert txns[0].merchant == expected_merchant, (
                f"fixture line {line!r} was treated as merchant text {position} the row"
            )


# -- _identify & can_parse tests --


class TestIdentifyAndCanParse:
    def test_can_parse_identifies_taishin_and_rejects_non_matching_inputs(self):
        parser = _make_parser()
        cases = [
            ("taishin", TAISHIN_FIRST_PAGE_TEXT, True),
            ("non-taishin", TAISHIN_NON_TAISHIN_PAGE_TEXT, False),
            ("empty-text", "", False),
            ("partial-match", "台新銀行 一般服務", False),
        ]
        for label, text, expected in cases:
            actual = parser.can_parse(make_statement_pages(make_mock_page(text)))
            assert actual is expected, (
                f"case {label!r}: expected {expected}, got {actual}"
            )

        assert parser.can_parse(make_statement_pages()) is False

    def test_can_parse_returns_false_on_error(self):
        parser = _make_parser()
        mock_page = make_mock_page("")
        mock_page.text.side_effect = Exception("page read failure")
        assert parser.can_parse(make_statement_pages(mock_page)) is False


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_billing_month_total_due_date(self):
        parser = _make_parser()
        page = make_mock_page(TAISHIN_FIRST_PAGE_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == EXPECTED_TAISHIN_BILLING_MONTH
        assert result.total_amount == EXPECTED_TAISHIN_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_TAISHIN_DUE_DATE

    def test_raises_on_missing_summary_fields(self):
        parser = _make_parser()
        cases = [
            ("missing-due-date", TAISHIN_SUMMARY_MISSING_DUE_DATE_TEXT, "繳費截止日"),
            ("missing-total", TAISHIN_SUMMARY_MISSING_TOTAL_TEXT, "應繳總額"),
            (
                "missing-billing-month",
                "台新銀行 信用卡帳單\n繳費截止日：2026/04/22\n本期應繳總額：NT$ 100\n",
                "帳單月份",
            ),
        ]
        for label, text, pattern in cases:
            with pytest.raises(ParseError, match=pattern):
                parse_fixture_result(parser, [make_mock_page(text)])


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [TAISHIN_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_basic_comma_and_multi_page_table_transactions(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser, self._make_pages_with_table(TAISHIN_TRANSACTION_ROWS), 2026, 3
        )
        assert len(txns) == 3
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 520
        assert txns[0].trans_date == date(2026, 3, 3)
        assert txns[0].posting_date == date(2026, 3, 5)
        assert txns[0].card_last4 == "6789"
        assert txns[1].amount == 2360

        table1 = [TAISHIN_TABLE_HEADER_ROW, TAISHIN_TRANSACTION_ROWS[0]]
        table2 = [TAISHIN_TABLE_HEADER_ROW, TAISHIN_TRANSACTION_ROWS[1]]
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
            ("no-tables", make_mock_page("no table content")),
            (
                "non-txn-table",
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
        table = [TAISHIN_TABLE_HEADER_ROW, *TAISHIN_TRANSACTION_ROWS]
        mock_page = make_mock_page(TAISHIN_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "TAISHIN"
        assert result.billing_month == EXPECTED_TAISHIN_BILLING_MONTH
        assert result.total_amount == EXPECTED_TAISHIN_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_TAISHIN_DUE_DATE
        assert len(result.transactions) == 3


# -- Helper-function / edge branch tests --


class TestRealRocTextEdges:
    """Edge branches inside _extract_transactions_real / _parse_taishin_real."""

    def _pages(self, text: str) -> list[StatementPage]:
        return cast(list[StatementPage], [make_mock_page(text)])

    def test_real_roc_refund_and_malformed_rows(self):
        parser = _make_parser()

        refund_txns = parse_fixture_transactions(
            parser, self._pages("109/01/03 109/01/03 退款－某商店 200\n"), 2020, 3
        )
        assert len(refund_txns) == 1
        assert refund_txns[0].amount == -200

        for label, line in [
            ("invalid-date", "109/13/45 109/01/03 商店 100\n"),
            ("non-numeric-amount", "109/01/03 109/01/03 商店 ,\n"),
        ]:
            txns = parse_fixture_transactions(parser, self._pages(line), 2020, 3)
            assert txns == (), f"case {label!r}: expected empty tuple, got {txns}"


class TestLegacyTextTiers:
    """Drive the legacy full / simple text fallbacks via _extract_transactions."""

    def _pages(self, text: str) -> list[StatementPage]:
        return cast(list[StatementPage], [make_mock_page(text)])

    def test_full_format_with_refund_and_invalid_date(self):
        parser = _make_parser()
        text = (
            "2026/03/01 2026/03/05 商店一 100\n2026/03/02 2026/03/06 退款－商店二 50\n"
        )
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
        assert len(txns) == 2
        assert sorted(t.amount for t in txns) == [-50, 100]

        invalid = parse_fixture_transactions(
            parser, self._pages("2026/13/45 2026/03/05 商店 100\n"), 2026, 3
        )
        assert invalid == ()

    def test_simple_format_with_refund_and_invalid_date(self):
        parser = _make_parser()
        text = "2026/03/01 商店一 100\n2026/03/02 退款－商店二 50\n"
        txns = parse_fixture_transactions(parser, self._pages(text), 2026, 3)
        assert len(txns) == 2
        assert sorted(t.amount for t in txns) == [-50, 100]

        invalid = parse_fixture_transactions(
            parser, self._pages("2026/13/45 商店 100\n"), 2026, 3
        )
        assert invalid == ()


# internal seam


class TestRealPdfFormat:
    def test_extracts_due_date_with_space_or_colon_separator(self):
        parser = _make_parser()
        cases = [
            (
                "space-separator",
                "台新銀行\n2024年11月份帳單\n"
                "帳務資訊\n繳款截止日 113/11/27\n本期應繳總額 1,000元\n",
            ),
            (
                "colon-separator",
                "台新銀行\n2024年11月份帳單\n"
                "繳款截止日：113/11/27\n本期應繳總額 1,000元\n",
            ),
        ]
        for label, text in cases:
            result = parse_fixture_result(parser, [make_mock_page(text)])
            assert result.due_date == date(2024, 11, 27), (
                f"case {label!r}: {result.due_date}"
            )

    def test_extracts_real_summary_and_prefers_cumulative_total(self):
        """Guard: must match 本期累計應繳金額 (35,366), not 上期應繳總額 (43,642)."""
        parser = _make_parser()
        page = make_mock_page(TAISHIN_REAL_SUMMARY_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == EXPECTED_TAISHIN_REAL_BILLING_MONTH
        assert result.total_amount == EXPECTED_TAISHIN_REAL_TOTAL_AMOUNT
        assert result.total_amount == 35366
        assert result.total_amount != 43642
        assert result.due_date == EXPECTED_TAISHIN_REAL_DUE_DATE

    def test_extracts_roc_text_transactions_year_and_card_last4(self):
        parser = _make_parser()
        txns = parse_fixture_transactions(
            parser,
            cast(list[StatementPage], [make_mock_page(TAISHIN_REAL_TRANSACTIONS_TEXT)]),
            2020,
            3,
        )

        # Expect: payment, instalment, gas, service fee, foreign, refund, apple
        assert len(txns) >= 6
        merchants = [t.merchant for t in txns]
        amounts = [t.amount for t in txns]
        assert any("付款已收到" in m for m in merchants)
        assert -18901 in amounts
        assert any("ＰＣＨＯＭＥ" in m for m in merchants)
        assert 993 in amounts
        assert any("ProDirectSoccer" in m for m in merchants)
        assert 3496 in amounts
        assert -2 in amounts

        # ROC 108 + 1911 = 2019
        year_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "108/12/27 108/12/27 您的付款已收到，謝謝您！ -18,901\n"
                    )
                ],
            ),
            2020,
            3,
        )
        assert len(year_txns) == 1
        assert year_txns[0].trans_date == date(2019, 12, 27)
        assert year_txns[0].amount == -18901

        card_text = (
            "ａＧｏＧｏ iCash 御璽卡 王小明 (卡號末四碼:1234)\n"
            "108/12/13 108/12/18 全國加油站文心站 TAICHU 800 TW\n"
        )
        card_txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [make_mock_page(card_text)]), 2020, 3
        )
        assert len(card_txns) == 1
        assert card_txns[0].card_last4 == "1234"

    def test_real_merchantless_transactions_variants(self):
        parser = _make_parser()

        single = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage], [make_mock_page("114/11/03 114/11/05 1,234 TW\n")]
            ),
            2025,
            3,
        )
        assert len(single) == 1
        assert single[0].merchant == UNREADABLE_MERCHANT_PLACEHOLDER
        assert single[0].amount == 1234
        assert single[0].trans_date == date(2025, 11, 3)
        assert single[0].posting_date == date(2025, 11, 5)

        no_country_neg = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "114/11/03 114/11/05 123\n114/11/04 114/11/06 -45 TW\n"
                    )
                ],
            ),
            2025,
            3,
        )
        assert [txn.merchant for txn in no_country_neg] == [
            UNREADABLE_MERCHANT_PLACEHOLDER,
            UNREADABLE_MERCHANT_PLACEHOLDER,
        ]
        assert [txn.amount for txn in no_country_neg] == [123, -45]

        with_card = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "御璽卡 (卡號末四碼:5678)\n114/11/03 114/11/05 1,234 TW\n"
                    )
                ],
            ),
            2025,
            3,
        )
        assert len(with_card) == 1
        assert with_card[0].merchant == UNREADABLE_MERCHANT_PLACEHOLDER
        assert with_card[0].card_last4 == "5678"

        mixed = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "114/11/03 114/11/05 SHOP123 123 TW\n"
                        "114/11/04 114/11/06 1,234 TW\n"
                    )
                ],
            ),
            2025,
            3,
        )
        assert [txn.merchant for txn in mixed] == [
            "SHOP123",
            UNREADABLE_MERCHANT_PLACEHOLDER,
        ]
        assert sum(txn.amount for txn in mixed) == 1357

    def test_real_wrapped_rows_recover_merchants_cities_and_card_switches(self):
        parser = _make_parser()

        wrapped = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "114/10/10 114/10/13 商家A 999 TW\n"
                        "商家B\n"
                        "114/10/10 114/10/13 9,999 TW\n"
                        "TAIPEI\n"
                        "商家C\n"
                        "114/10/28 114/10/30 999 TW\n"
                        "TAIPEI\n"
                        "114/11/03 114/11/04 商家D 99 TW\n"
                    )
                ],
            ),
            2025,
            3,
        )
        assert [txn.merchant for txn in wrapped] == [
            "商家A",
            "商家B TAIPEI",
            "商家C TAIPEI",
            "商家D",
        ]
        assert [txn.amount for txn in wrapped] == [999, 9999, 999, 99]

        switched = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "GogoroRewards商務御璽卡 (卡號末四碼:9999)\n"
                        "商家E\n"
                        "114/10/23 114/10/27 999 TW\n"
                        "商家F\n"
                        "遠傳 friDay 聯名鈦金卡(一卡通) (卡號末四碼:1111)\n"
                        "114/10/28 114/10/30 商家G 500 TW\n"
                    )
                ],
            ),
            2025,
            3,
        )
        assert [txn.merchant for txn in switched] == ["商家E 商家F", "商家G"]
        assert [txn.card_last4 for txn in switched] == ["9999", "1111"]
        assert [txn.amount for txn in switched] == [999, 500]

    def test_real_wrapped_row_boundaries(self):
        parser = _make_parser()
        cases = [
            (
                "skip-amount-and-summary-suffix",
                "商家A\n"
                "114/10/01 114/10/01 100 TW\n"
                "商品 123\n"
                "114/10/02 114/10/02 商家B 200 TW\n"
                "商家C\n"
                "114/10/03 114/10/03 300 TW\n"
                "本期累計應繳金額 999\n",
                ["商家A", "商家B", "商家C"],
                [100, 200, 300],
            ),
            (
                "at-most-one-following-line",
                "商家A\n114/10/01 114/10/01 100 TW\nTAIPEI\n商家B\n",
                ["商家A TAIPEI"],
                [100],
            ),
            (
                "leave-name-for-next-merchantless-row",
                "商家A\n114/10/01 114/10/01 100 TW\n"
                "商家B\n114/10/02 114/10/02 200 TW\n",
                ["商家A", "商家B"],
                [100, 200],
            ),
            (
                "inline-merchant-does-not-take-following-line",
                "114/10/01 114/10/02 商家A 100 TW\n"
                "TAIPEI\n"
                "114/10/03 114/10/04 商家B 200 TW\n",
                ["商家A", "商家B"],
                [100, 200],
            ),
        ]
        for label, text, expected_merchants, expected_amounts in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(text)]), 2025, 3
            )
            assert [txn.merchant for txn in txns] == expected_merchants, (
                f"case {label!r}: merchants mismatch"
            )
            assert [txn.amount for txn in txns] == expected_amounts, (
                f"case {label!r}: amounts mismatch"
            )

    def test_real_wrapped_negative_row_recovers_description_and_refund_sign(self):
        parser = _make_parser()
        page = make_mock_page(
            "自動扣款\n"
            "114/10/27 114/10/27 -9,999 TW\n"
            "退款\n"
            "114/10/28 114/10/29 123 TW\n"
        )

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2025, 3
        )

        assert [txn.merchant for txn in txns] == ["自動扣款", "退款"]
        assert [txn.amount for txn in txns] == [-9999, -123]

    def test_real_known_non_merchant_labels_are_not_recovered_or_appended(self):
        parser = _make_parser()
        for label in _TAISHIN_NON_MERCHANT_TEST_LINES:
            before_page = make_mock_page(f"{label}\n114/10/01 114/10/01 100 TW\n")
            before_txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [before_page]), 2025, 3
            )
            assert len(before_txns) == 1, f"case before/{label!r}: expected 1 txn"
            assert before_txns[0].merchant == UNREADABLE_MERCHANT_PLACEHOLDER, (
                f"case before/{label!r}: label recovered as merchant"
            )
            assert before_txns[0].amount == 100

            after_page = make_mock_page(f"商家A\n114/10/01 114/10/01 100 TW\n{label}\n")
            after_txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [after_page]), 2025, 3
            )
            assert len(after_txns) == 1, f"case after/{label!r}: expected 1 txn"
            assert after_txns[0].merchant == "商家A", (
                f"case after/{label!r}: label appended as suffix"
            )
            assert after_txns[0].amount == 100

    def test_real_column_headers_are_not_recovered_or_appended(self):
        parser = _make_parser()
        headers = [
            "消費日 入帳起息日消費明細 新臺幣金額 外幣折算日 消費地 幣別 外幣金額",
            (
                "消費日  入帳起息日  消費明細  新臺幣金額  "
                "外幣折算日  消費地  幣別  外幣金額"
            ),
            "交易日 入帳日 卡號末四碼 交易說明 金額",
        ]
        for header in headers:
            page = make_mock_page(f"{header}\n114/10/01 114/10/01 100 TW\n")
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 3
            )
            assert len(txns) == 1, f"case header/{header!r}: expected 1 txn"
            assert txns[0].merchant == UNREADABLE_MERCHANT_PLACEHOLDER, (
                f"case header/{header!r}: header recovered as merchant"
            )

        suffix_page = make_mock_page(
            "商家A\n"
            "114/10/01 114/10/01 100 TW\n"
            f"{headers[0]}\n"
            "114/10/02 114/10/02 200 TW\n"
        )
        suffix_txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [suffix_page]), 2025, 3
        )
        assert [txn.merchant for txn in suffix_txns] == [
            "商家A",
            UNREADABLE_MERCHANT_PLACEHOLDER,
        ]
        assert [txn.amount for txn in suffix_txns] == [100, 200]

    def test_real_brand_mention_and_rejected_merchant_lines(self):
        parser = _make_parser()

        brand_payment = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [make_mock_page("台新銀行自動扣繳\n115/10/27 115/10/27 -9,999\n")],
            ),
            2026,
            3,
        )
        assert len(brand_payment) == 1
        assert brand_payment[0].merchant == "台新銀行自動扣繳"
        assert brand_payment[0].amount == -9999

        rejected_cases = [
            ("title-line", "台新銀行\n115/10/27 115/10/27 999\n", 2026),
            (
                "interest-line-no-suffix",
                "循環信用利息 322\n114/10/01 114/10/01 100 TW\nTAIPEI\n",
                2025,
            ),
            ("standalone-number", "商家 101\n114/10/01 114/10/01 100 TW\n", 2025),
        ]
        for label, text, year in rejected_cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(text)]), year, 3
            )
            assert len(txns) == 1, f"case {label!r}: expected 1 txn"
            assert txns[0].merchant == UNREADABLE_MERCHANT_PLACEHOLDER, (
                f"case {label!r}: got {txns[0].merchant!r}"
            )

        fx_summary_page = make_mock_page(
            "114/10/01 114/10/01 商家A 100 TW\n"
            "0103 GB GBP 87.78\n"
            "114/10/02 114/10/02 200 TW\n"
            "本期累計應繳金額\n"
            "114/10/03 114/10/03 300 TW\n"
        )
        fx_summary_txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [fx_summary_page]), 2025, 3
        )
        assert [txn.merchant for txn in fx_summary_txns] == [
            "商家A",
            UNREADABLE_MERCHANT_PLACEHOLDER,
            UNREADABLE_MERCHANT_PLACEHOLDER,
        ]
        assert [txn.amount for txn in fx_summary_txns] == [100, 200, 300]
