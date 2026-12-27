"""EsunV1Parser unit tests.

Tests internal methods (_identify, _extract_summary, _extract_transactions)
using text fixtures, not real PDFs.
"""

import sys
from datetime import date
from decimal import Decimal
from typing import cast

import pytest

from ccas.parser.base import ParseError
from ccas.parser.pages import StatementPage
from ccas.parser.result import (
    ForeignCurrencyBalance,
    QualityFinding,
    assess_parse_result,
)

from .conftest import (
    ESUN_FIRST_PAGE_TEXT,
    ESUN_NON_ESUN_PAGE_TEXT,
    ESUN_REAL_PAGE0_TEXT,
    ESUN_REAL_PAGE1_TEXT,
    ESUN_REAL_PAGE2_TEXT,
    ESUN_SUMMARY_MISSING_DUE_DATE_TEXT,
    ESUN_SUMMARY_MISSING_TOTAL_TEXT,
    ESUN_TABLE_HEADER_ROW,
    ESUN_TRANSACTION_ROWS,
    EXPECTED_ESUN_BILLING_MONTH,
    EXPECTED_ESUN_DUE_DATE,
    EXPECTED_ESUN_REAL_BILLING_MONTH,
    EXPECTED_ESUN_REAL_DUE_DATE,
    EXPECTED_ESUN_REAL_TOTAL_AMOUNT,
    EXPECTED_ESUN_TOTAL_AMOUNT,
    make_mock_page,
    make_statement_pages,
    parse_fixture_result,
    parse_fixture_transactions,
)


def _make_parser():
    """Import and instantiate EsunV1Parser (deferred import)."""
    from ccas.parser.banks.esun_v1 import EsunV1Parser

    return EsunV1Parser()


ESUN_2026_OCT_REPORTER_TEXT = (
    "玉山 信用卡帳單\n"
    "親愛的 [NAME] 您好：\n"
    "這是您 2026年10月 信用卡帳單，感謝您使用電子帳單讓地球更美麗，\n"
    "敬祝招財納福，Smile每一天！ 12,345 元\n"
    "12,345 元 123,456 元\n"
    "2026/12/07 7.88%\n"
    "1,234 元 至 2026/12\n"
    "2026/11/21 12,345 / 123,456 元\n"
    "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額\n"
    "TWD 0 12,345 12,345 1,234\n"
    "※2026/10/17起，紙本帳單當期臺幣應繳總金額為「無需繳款」或「1,234元（含）以下」，將以「郵簡專函」寄送。\n"
    "本期應繳總金額： TWD 12,345\n"
    "11/06 感謝您辦理本行自動轉帳繳款！ TWD -12,345\n"
    "09/29 11/21 蘋果電腦－台灣－ＥＣ－分期 分12期之第12期 TWD 12,345 TWD 1,234\n"
    "11/21 11/21 e point折抵消費 TWD -1,234\n"
)


def _parse_synthetic_text(parser, text: str):
    return parser.parse(make_statement_pages(make_mock_page(text)))


def _reporter_text_with_notice_threshold(
    summary_row: str, summary_total_line: str
) -> str:
    text = ESUN_2026_OCT_REPORTER_TEXT.replace(
        "TWD 0 12,345 12,345 1,234", summary_row
    ).replace("本期應繳總金額： TWD 12,345", summary_total_line)
    text = text.replace(
        "※2026/10/17起，紙本帳單當期臺幣應繳總金額為「無需繳款」或「1,234元（含）以下」，將以「郵簡專函」寄送。",
        "",
    )
    notice = (
        "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，"
        "將以「郵簡專函」方式寄送帳單。\n"
    )
    return text.replace("2026/12/07 7.88%\n", "2026/12/07 7.88%\n" + notice)


# -- _identify & can_parse tests --


class TestIdentifyAndCanParse:
    def test_can_parse_identifies_esun_and_rejects_non_matching(self):
        parser = _make_parser()
        cases = [
            ("esun", ESUN_FIRST_PAGE_TEXT, True),
            ("non-esun", ESUN_NON_ESUN_PAGE_TEXT, False),
            ("empty-text", "", False),
            ("partial-match", "玉山銀行 一般服務", False),
            (
                "spans-all-pages",
                ESUN_REAL_PAGE0_TEXT + "\n" + ESUN_REAL_PAGE2_TEXT,
                True,
            ),
            ("unrelated", "無關文字", False),
        ]
        for label, text, expected in cases:
            actual = parser.can_parse(make_statement_pages(make_mock_page(text)))
            assert actual is expected, (
                f"case {label!r}: expected {expected}, got {actual}"
            )

    def test_can_parse_returns_false_on_error(self):
        parser = _make_parser()
        mock_page = make_mock_page("")
        mock_page.text.side_effect = Exception("page read failure")
        assert parser.can_parse(make_statement_pages(mock_page)) is False


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_standard_roc_and_real_summaries(self):
        parser = _make_parser()

        std = parse_fixture_result(parser, [make_mock_page(ESUN_FIRST_PAGE_TEXT)])
        assert std.billing_month == EXPECTED_ESUN_BILLING_MONTH
        assert std.total_amount == EXPECTED_ESUN_TOTAL_AMOUNT
        assert std.due_date == EXPECTED_ESUN_DUE_DATE

        roc_month_text = (
            "玉山銀行 信用卡帳單\n"
            "115年03月份帳單\n"
            "繳費截止日：2026/04/15\n"
            "本期應繳總額：NT$ 100\n"
        )
        assert (
            parse_fixture_result(parser, [make_mock_page(roc_month_text)]).billing_month
            == "2026-03"
        )

        roc_due_text = (
            "玉山銀行 信用卡帳單\n"
            "2026年03月份帳單\n"
            "繳費截止日：115/04/15\n"
            "本期應繳總額：NT$ 100\n"
        )
        assert parse_fixture_result(
            parser, [make_mock_page(roc_due_text)]
        ).due_date == date(2026, 4, 15)

        real = parse_fixture_result(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(ESUN_REAL_PAGE0_TEXT),
                    make_mock_page(ESUN_REAL_PAGE1_TEXT),
                    make_mock_page(ESUN_REAL_PAGE2_TEXT),
                ],
            ),
        )
        assert real.billing_month == EXPECTED_ESUN_REAL_BILLING_MONTH
        assert real.total_amount == EXPECTED_ESUN_REAL_TOTAL_AMOUNT
        assert real.due_date == EXPECTED_ESUN_REAL_DUE_DATE

    def test_raises_on_missing_summary_fields(self):
        parser = _make_parser()
        cases = [
            ("missing-due-date", ESUN_SUMMARY_MISSING_DUE_DATE_TEXT, "繳費截止日"),
            ("missing-total", ESUN_SUMMARY_MISSING_TOTAL_TEXT, "應繳總額"),
            (
                "missing-billing-month",
                "玉山銀行 信用卡帳單\n繳費截止日：2026/04/15\n本期應繳總額：NT$ 100\n",
                "帳單月份",
            ),
        ]
        for label, text, pattern in cases:
            with pytest.raises(ParseError, match=pattern):
                parse_fixture_result(parser, [make_mock_page(text)])


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [ESUN_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_table_transactions_variants(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser, self._make_pages_with_table(ESUN_TRANSACTION_ROWS), 2026, 3
        )
        assert len(txns) == 3
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 350
        assert txns[0].trans_date == date(2026, 3, 1)
        assert txns[0].posting_date == date(2026, 3, 3)
        assert txns[0].card_last4 == "4567"
        assert txns[1].amount == 1280

        table1 = [ESUN_TABLE_HEADER_ROW, ESUN_TRANSACTION_ROWS[0]]
        table2 = [ESUN_TABLE_HEADER_ROW, ESUN_TRANSACTION_ROWS[1]]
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

        three_col_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "",
                        tables=[
                            [
                                ["交易日", "交易說明", "金額"],
                                ["03/01", "全家便利商店", "350"],
                            ]
                        ],
                    )
                ],
            ),
            2026,
            3,
        )
        assert len(three_col_txns) == 1
        assert three_col_txns[0].merchant == "全家便利商店"
        assert three_col_txns[0].amount == 350
        assert three_col_txns[0].posting_date is None
        assert three_col_txns[0].card_last4 is None

        # Accounting-style (500) amount cell → -500
        paren_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "",
                        tables=[
                            [
                                ["交易日", "交易說明", "金額"],
                                ["03/01", "某商店退貨沖銷", "(500)"],
                            ]
                        ],
                    )
                ],
            ),
            2026,
            3,
        )
        assert len(paren_txns) == 1
        assert paren_txns[0].amount == -500

    def test_returns_empty_for_no_tables_and_skips_malformed_row_with_warning(
        self, caplog
    ):
        parser = _make_parser()

        assert (
            parse_fixture_transactions(
                parser,
                cast(list[StatementPage], [make_mock_page("no table content")]),
                2026,
                3,
            )
            == ()
        )

        bad_row = ["03/01", "", "", "", "not-a-number"]
        bad_txns = parse_fixture_transactions(
            parser, self._make_pages_with_table([bad_row]), 2026, 3
        )
        assert len(bad_txns) == 0
        assert "跳過" in caplog.text or "warning" in caplog.text.lower()

    def test_extracts_text_fallback_full_and_simple_formats(self):
        parser = _make_parser()

        full_text = (
            "交易明細\n"
            "2026/03/01  2026/03/03  全家便利商店  350\n"
            "2026/03/08  2026/03/10  蝦皮購物  1280\n"
        )
        full_txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [make_mock_page(full_text)]), 2026, 3
        )
        assert len(full_txns) == 2
        assert full_txns[0].merchant == "全家便利商店"
        assert full_txns[0].amount == 350
        assert full_txns[0].posting_date == date(2026, 3, 3)

        simple_txns = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage], [make_mock_page("2026/03/01  全家便利商店  350\n")]
            ),
            2026,
            3,
        )
        assert len(simple_txns) == 1
        assert simple_txns[0].merchant == "全家便利商店"
        assert simple_txns[0].posting_date is None

    def test_refund_and_payment_sign_handling(self):
        parser = _make_parser()
        cases = [
            ("refund-keyword-positive", "03/09 退款-某連鎖商店 TWD 500\n", -500),
            (
                "payment-already-negative",
                "03/09 感謝您辦理本行自動轉帳繳款 TWD -10,615\n",
                -10615,
            ),
        ]
        for label, text, expected_amount in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(text)]), 2026, 3
            )
            assert len(txns) == 1, f"case {label!r}: expected 1 txn"
            assert txns[0].amount == expected_amount, f"case {label!r}: amount"

    def test_extract_transactions_real_format(self):
        parser = _make_parser()
        page0 = make_mock_page(ESUN_REAL_PAGE0_TEXT)
        page1 = make_mock_page(ESUN_REAL_PAGE1_TEXT)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page0, page1]), 2026, 3
        )

        # Expect: refund -10615 + 2 consumption rows = 3 items
        assert len(txns) == 3
        refund = next(t for t in txns if t.amount == -10615)
        # The February statement closes in March, so its March row is this year's.
        assert refund.trans_date == date(2026, 3, 9)

        consumption_142 = next(t for t in txns if t.amount == 142)
        assert consumption_142.trans_date == date(2026, 2, 12)
        assert consumption_142.posting_date == date(2026, 2, 23)
        assert "某百貨分店" in consumption_142.merchant


# -- parse full flow tests --


class TestParse:
    def test_parse_returns_complete_result(self):
        parser = _make_parser()
        table = [ESUN_TABLE_HEADER_ROW, *ESUN_TRANSACTION_ROWS]
        mock_page = make_mock_page(ESUN_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "ESUN"
        assert result.billing_month == EXPECTED_ESUN_BILLING_MONTH
        assert result.total_amount == EXPECTED_ESUN_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_ESUN_DUE_DATE
        assert len(result.transactions) == 3

    def test_reporter_sample_unlabeled_due_dates_and_installment_rows(self):
        parser = _make_parser()

        result = _parse_synthetic_text(parser, ESUN_2026_OCT_REPORTER_TEXT)
        assert result.billing_month == "2026-10"
        assert result.due_date == date(2026, 12, 7)
        assert result.total_amount == 12345

        for due_line, expected_due_date in [
            ("115/04/07 7.88%", date(2026, 4, 7)),
            ("2026/12/07 7.88%", date(2026, 12, 7)),
        ]:
            text = ESUN_2026_OCT_REPORTER_TEXT.replace(
                "2026/12/07 7.88%", due_line
            ).replace("無需繳款", "免郵寄")
            parsed = _parse_synthetic_text(parser, text)
            assert parsed.due_date == expected_due_date, f"case {due_line!r}"

        clean_result = _parse_synthetic_text(
            parser, ESUN_2026_OCT_REPORTER_TEXT.replace("無需繳款", "免郵寄")
        )
        installment = next(
            txn for txn in clean_result.transactions if txn.amount == 1234
        )
        refund = next(txn for txn in clean_result.transactions if txn.amount == -1234)
        payment = next(
            txn
            for txn in clean_result.transactions
            if txn.merchant == "感謝您辦理本行自動轉帳繳款！"
        )
        assert len(clean_result.transactions) == 3
        assert "TWD 12,345" not in installment.merchant
        assert installment.merchant == "蘋果電腦－台灣－ＥＣ－分期 分12期之第12期"
        assert refund.merchant == "e point折抵消費"
        assert payment.amount == -12345

    def test_notice_threshold_and_total_extractors(self):
        from ccas.parser.banks.esun_v1 import (
            _ESUN_TOTAL_AMOUNT_EXTRACTORS,
            _RE_TOTAL_AMOUNT,
        )
        from ccas.parser.bill_summary import SummarySource, first_value

        parser = _make_parser()

        # Notice threshold does not replace positive summary total.
        pos_text = _reporter_text_with_notice_threshold("TWD 0 1,500 1,500 100", "")
        assert _parse_synthetic_text(parser, pos_text).total_amount == 1500

        # Negative summary total with notice parses instead of skipping.
        neg_text = _reporter_text_with_notice_threshold(
            "TWD 0 -63 -63 0", "本期應繳總金額： TWD -63"
        )
        assert (
            first_value(
                _ESUN_TOTAL_AMOUNT_EXTRACTORS,
                SummarySource(neg_text, neg_text, neg_text),
            )
            == -63
        )
        table_only = neg_text.replace("本期應繳總金額： TWD -63", "")
        assert (
            first_value(
                _ESUN_TOTAL_AMOUNT_EXTRACTORS,
                SummarySource(table_only, table_only, table_only),
            )
            == -63
        )
        neg_result = _parse_synthetic_text(parser, neg_text)
        assert neg_result.total_amount == -63
        assert neg_result.statement_balance is not None
        assert neg_result.statement_balance.carried_balance == 0
        assert neg_result.statement_balance.new_charges == -63

        # Notice threshold without summary total raises missing-total ParseError.
        missing_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "2026/12/07 7.88%",
                "本期應繳總金額： 新台幣 5,000",
                "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，將以「郵簡專函」方式寄送帳單。",
            ]
        )
        assert (
            first_value(
                _ESUN_TOTAL_AMOUNT_EXTRACTORS,
                SummarySource(missing_text, missing_text, missing_text),
            )
            is None
        )
        with pytest.raises(ParseError, match="應繳總額") as exc_info:
            _parse_synthetic_text(parser, missing_text)
        assert "zero-balance" not in str(exc_info.value)

        # Legacy labeled total still parses; unanchored negative rejected.
        legacy_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "繳費截止日：2026/12/07",
                "本期應繳總額：NT$ 12,345",
            ]
        )
        assert _parse_synthetic_text(parser, legacy_text).total_amount == 12345
        assert _RE_TOTAL_AMOUNT.search("應繳金額-500") is None

        # Unicode minus accepted in labeled and table summaries.
        assert (
            first_value(
                _ESUN_TOTAL_AMOUNT_EXTRACTORS, SummarySource("本期應繳總金額： TWD −63")
            )
            == -63
        )
        table_text = (
            "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額\n"
            "TWD 0 −63 −63 0"
        )
        assert (
            first_value(_ESUN_TOTAL_AMOUNT_EXTRACTORS, SummarySource(table_text)) == -63
        )

    def test_summary_table_total_column_variants(self):
        parser = _make_parser()
        cases = [
            ("standard-carry", "TWD 1,000 12,345 13,345 1,234", 13345),
            ("large-carry", "TWD 1,234,567 2 1,234,569 100", 1234569),
            ("negative-previous", "TWD -500 1,000 500 100", 500),
        ]
        for label, summary_row, expected_total in cases:
            text = ESUN_2026_OCT_REPORTER_TEXT.replace(
                "TWD 0 12,345 12,345 1,234", summary_row
            ).replace("本期應繳總金額： TWD 12,345\n", "")
            result = _parse_synthetic_text(parser, text)
            assert result.total_amount == expected_total, f"case {label!r}: total"

    def test_zero_balance_statements_raise_zero_balance_error(self):
        from ccas.parser.zero_balance import ZeroBalanceStatement

        parser = _make_parser()
        oversized = "9" * (sys.get_int_max_str_digits() + 1)
        cases = [
            (
                "zero-with-due-date",
                "\n".join(
                    [
                        "玉山 信用卡帳單",
                        "這是您 2026年10月 信用卡帳單",
                        "2026/12/07 7.88%",
                        (
                            "繳款幣別 上期未繳餘額 本期新增款項 "
                            "本期應繳總金額 本期最低應繳金額"
                        ),
                        "TWD 0 0 0 0",
                        "本期應繳總金額： TWD 0",
                    ]
                ),
            ),
            (
                "zero-without-due-date-and-zero-jpy",
                "\n".join(
                    [
                        "玉山 信用卡帳單",
                        "這是您 2026年10月 信用卡帳單",
                        (
                            "繳款幣別 上期未繳餘額 本期新增款項 "
                            "本期應繳總金額 本期最低應繳金額"
                        ),
                        "TWD 0 0 0 0",
                        "JPY 0.00 0.00 0.00 0.00",
                        "本期應繳總金額： TWD 0",
                    ]
                ),
            ),
            (
                "zero-precedes-oversized-balance-int",
                "\n".join(
                    [
                        "玉山 信用卡帳單",
                        "這是您 2026年10月 信用卡帳單",
                        "2026/12/07 7.88%",
                        (
                            "繳款幣別 上期未繳餘額 本期新增款項 "
                            "本期應繳總金額 本期最低應繳金額"
                        ),
                        f"TWD {oversized} -{oversized} 0 0",
                        "本期應繳總金額： TWD 0",
                    ]
                ),
            ),
        ]
        for label, text in cases:
            with pytest.raises(
                ZeroBalanceStatement, match="zero-balance historical bill"
            ):
                _parse_synthetic_text(parser, text)

    def test_footnote_without_extractable_total_does_not_raise_zero_balance(self):
        text = (
            "這是您 2026年10月 信用卡帳單\n"
            "※紙本帳單當期臺幣應繳總金額為「無需繳款」或「1,234元（含）以下」，將以郵簡專函寄送。"
        )
        with pytest.raises(ParseError, match="帳單摘要缺失") as exc_info:
            _parse_synthetic_text(_make_parser(), text)
        assert "zero-balance" not in str(exc_info.value)


class TestIssue213TrailingMarkerAndJpySection:
    def test_twd_rows_with_optional_trailing_marker_and_order_reconciliation(self):
        parser = _make_parser()
        cases = [
            ("10/26 10/29 家樂福量販店－自助 TWD 404 A", 404),
            ("11/17 11/20 優食－便當店 TWD 1,705 A", 1705),
            ("11/01 11/05 連加＊商店甲 TWD 214", 214),
            ("11/21 11/21 卡一般消費１％現金回饋 TWD -16", -16),
        ]
        for line, expected_amount in cases:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(line)]), 2025, 11
            )
            assert [t.amount for t in txns] == [expected_amount], f"case {line!r}"

        page_text = "\n".join(
            [
                "本期消費明細：",
                "10/26 10/29 家樂福量販店－自助 TWD 404 A",
                "11/01 11/05 連加＊商店甲 TWD 214",
                "11/21 11/21 卡一般消費１％現金回饋 TWD -16",
                "11/17 11/20 優食－便當店 TWD 1,705 A",
                "本期合計： TWD 2,307",
            ]
        )
        page_txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [make_mock_page(page_text)]), 2025, 11
        )
        assert [t.amount for t in page_txns] == [404, 214, -16, 1705]
        assert sum(t.amount for t in page_txns) == 2307

    def test_jpy_section_skipped_with_warning_and_twd_preserved(self, caplog):
        parser = _make_parser()
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 136 2,307 2,443 1,000",
                "JPY 0.00 6,000.00 6,000.00 6,000.00",
                "上期應繳金額： TWD 136",
                "本期消費明細：",
                "10/26 10/29 家樂福量販店－自助 TWD 404 A",
                "11/01 11/05 連加＊商店甲 TWD 214",
                "11/21 11/21 卡一般消費１％現金回饋 TWD -16",
                "11/17 11/20 優食－便當店 TWD 1,705 A",
                "本期合計： TWD 2,307",
                "本期應繳總金額： TWD 2,443",
                "上期應繳金額： JPY 0.00",
                "本期消費明細：",
                (
                    "11/06 11/13 SUICA KEITAIKESSAI JPN SHIBUYA-KU 11/11 "
                    "JPY 1,000.00 JPY 1,000.00 A"
                ),
                (
                    "11/06 11/13 SUICA KEITAIKESSAI JPN SHIBUYA-KU 11/11 "
                    "JPY 5,000.00 JPY 5,000.00 A"
                ),
                "本期合計： JPY 6,000.00",
                "本期應繳總金額： JPY 6,000.00",
            ]
        )

        with caplog.at_level("WARNING", logger="ccas.parser.banks.esun_v1"):
            result = _parse_synthetic_text(parser, text)

        assert result.total_amount == 2443
        assert result.min_payment == 1000
        assert [t.amount for t in result.transactions] == [404, 214, -16, 1705]

        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.levelname == "WARNING" and "找不到摘要列" not in r.getMessage()
        ]
        assert len(warnings) == 1
        assert "JPY" in warnings[0]
        assert "2" in warnings[0]
        for forbidden in ("SUICA", "SHIBUYA", "1,000", "5,000", "6,000"):
            assert forbidden not in warnings[0]

    def test_merchant_three_letter_token_not_logged_as_foreign_currency(self, caplog):
        parser = _make_parser()
        page_text = "\n".join(
            [
                "10/26 10/29 家樂福量販店－自助 TWD 404 A",
                "11/05 11/06 SHOP KFC 120",
            ]
        )
        page = make_mock_page(page_text)

        with caplog.at_level("WARNING", logger="ccas.parser.banks.esun_v1"):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 11
            )

        assert [t.amount for t in txns] == [404]
        warnings = [
            r.getMessage()
            for r in caplog.records
            if r.levelname == "WARNING" and "找不到摘要列" not in r.getMessage()
        ]
        assert warnings == []


class TestIssue239ZeroBalanceAndMultiCurrency:
    def test_foreign_balances_extraction_dedup_and_conflict_exclusion(self):
        parser = _make_parser()

        dedup_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 −63 −63 0",
                "JPY 0.00 6,000.00 6,000.00 3,500.00",
                "USD -10.50 25.00 14.50 5.00",
                "TWD 0 −63 −63 0",
            ]
        )
        dedup_parsed = _parse_synthetic_text(parser, dedup_text)
        assert dedup_parsed.total_amount == -63
        assert dedup_parsed.foreign_balances == (
            ForeignCurrencyBalance("JPY", Decimal("6000.00"), Decimal("3500.00")),
            ForeignCurrencyBalance("USD", Decimal("14.50"), Decimal("5.00")),
        )

        conflict_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 500 500 500",
                "JPY 0.00 6,000.00 6,000.00 3,500.00",
                "JPY 0.00 7,000.00 7,000.00 3,500.00",
                "USD 0.00 12.34 12.34 5.00",
                "USD 0.00 12.34 12.34 5.00",
            ]
        )
        conflict_parsed = _parse_synthetic_text(parser, conflict_text)
        assert conflict_parsed.total_amount == 500
        assert conflict_parsed.foreign_balances == (
            ForeignCurrencyBalance("USD", Decimal("12.34"), Decimal("5.00")),
        )

    def test_twd_zero_or_overpayment_with_nonzero_jpy_captures_cleanly(self):
        parser = _make_parser()
        cases = [
            (
                "twd-zero-nonzero-jpy",
                "\n".join(
                    [
                        "玉山 信用卡帳單",
                        "這是您 114年11月 信用卡帳單",
                        "2025/12/07 7.88%",
                        "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，將以「郵簡專函」方式寄送帳單。",
                        (
                            "繳款幣別 上期未繳餘額 本期新增款項 "
                            "本期應繳總金額 本期最低應繳金額"
                        ),
                        "TWD 0 0 0 0",
                        "JPY 0.00 6,000.00 6,000.00 3,500.00",
                        "本期應繳總金額： TWD 0",
                        "本期應繳總金額： JPY 6,000.00",
                    ]
                ),
                0,
                False,
            ),
            (
                "twd-overpayment-nonzero-jpy",
                "\n".join(
                    [
                        "玉山 信用卡帳單",
                        "這是您 114年11月 信用卡帳單",
                        "2025/12/07 7.88%",
                        "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，將以「郵簡專函」方式寄送帳單。",
                        (
                            "繳款幣別 上期未繳餘額 本期新增款項 "
                            "本期應繳總金額 本期最低應繳金額"
                        ),
                        "TWD 0 -63 -63 0",
                        "JPY 0.00 6,000.00 6,000.00 3,500.00",
                        "本期應繳總金額： TWD -63",
                        "11/21 11/21 現金回饋折抵 TWD -63",
                    ]
                ),
                -63,
                True,
            ),
        ]
        expected_jpy = (
            ForeignCurrencyBalance(
                currency="JPY",
                total_amount=Decimal("6000.00"),
                min_payment=Decimal("3500.00"),
            ),
        )
        for label, text, expected_total, check_confidence in cases:
            parsed = _parse_synthetic_text(parser, text)
            assessment = assess_parse_result(
                parsed, method="rules", bank_checks=parser.quality_checks
            )
            finalized = assessment.result
            assert parsed.total_amount == expected_total, f"case {label!r}: total"
            assert parsed.foreign_balances == expected_jpy, f"case {label!r}: foreign"
            assert finalized.findings == (), f"case {label!r}: findings"
            assert finalized.needs_review is False, f"case {label!r}: needs_review"
            assert finalized.review_reasons == (), f"case {label!r}: review_reasons"
            assert assessment.acceptable is True, f"case {label!r}: acceptable"
            if check_confidence:
                assert finalized.parse_confidence == 1.0, f"case {label!r}: confidence"

    def test_twd_zero_with_activity_is_persisted_not_skipped(self):
        parser = _make_parser()

        netting_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "2026/12/07 7.88%",
                "※紙本帳單當期臺幣應繳總金額為「無需繳款」",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 0 0 0",
                "本期應繳總金額： TWD 0",
                "10/10 10/12 某商店消費 TWD 500",
                "10/15 10/17 某商店退款 TWD -500",
            ]
        )
        netting = _parse_synthetic_text(parser, netting_text)
        netting_assess = assess_parse_result(
            netting, method="rules", bank_checks=parser.quality_checks
        )
        assert netting.total_amount == 0
        assert [t.amount for t in netting.transactions] == [500, -500]
        assert netting_assess.result.needs_review is False
        assert netting_assess.acceptable is True

        payment_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "2026/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 0 0 0",
                "本期應繳總金額： TWD 0",
                "11/06 感謝您辦理本行自動轉帳繳款！ TWD -12,345",
            ]
        )
        payment = _parse_synthetic_text(parser, payment_text)
        payment_assess = assess_parse_result(
            payment, method="rules", bank_checks=parser.quality_checks
        )
        assert payment.total_amount == 0
        assert len(payment.transactions) == 1
        assert payment_assess.result.needs_review is False
        assert payment_assess.acceptable is True

        foreign_only_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 0 0 0",
                "JPY 0.00 0.00 0.00 0.00",
                "本期應繳總金額： TWD 0",
                "11/06 11/13 SUICA JPN 11/11 JPY 1,000.00 JPY 1,000.00 A",
                "11/08 11/13 SUICA REFUND JPN 11/11 JPY -1,000.00 JPY -1,000.00 A",
            ]
        )
        foreign_only = _parse_synthetic_text(parser, foreign_only_text)
        assert foreign_only.total_amount == 0
        assert not any(
            "外幣交易明細" in f.reason
            for f in assess_parse_result(foreign_only, method="rules").result.findings
        )

    def test_foreign_transactions_without_foreign_summary_row_emit_finding(self):
        parser = _make_parser()

        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 404 404 404",
                "本期應繳總金額： TWD 404",
                "10/26 10/29 家樂福量販店－自助 TWD 404 A",
                "11/06 11/13 SUICA KEITAIKESSAI JPN 11/11 JPY 1,000.00 JPY 1,000.00 A",
            ]
        )
        parsed = _parse_synthetic_text(parser, text)
        assessment = assess_parse_result(
            parsed, method="rules", bank_checks=parser.quality_checks
        )
        finalized = assessment.result
        assert parsed.foreign_balances == ()
        assert len(finalized.findings) == 1
        assert finalized.findings[0] == QualityFinding(
            finalized.findings[0].reason, blocking=False
        )
        assert finalized.needs_review is True
        assert finalized.review_reasons == (finalized.findings[0].reason,)
        assert finalized.findings[0].blocking is False
        assert assessment.acceptable is True

        # Table-parsed transactions still count foreign txn lines.
        table_text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年03月 信用卡帳單",
                "繳費截止日：2026/04/15",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 500 500 500",
                "本期應繳總金額： TWD 500",
                "03/06 03/13 SUICA KEITAIKESSAI JPN 03/11 JPY 1,000.00 JPY 1,000.00 A",
            ]
        )
        table = [
            ["交易日", "商店名稱", "金額"],
            ["2026/03/10", "全聯福利中心", "500"],
        ]
        table_parsed = parser.parse(
            make_statement_pages(make_mock_page(table_text, tables=[table]))
        )
        table_findings = assess_parse_result(
            table_parsed, method="rules"
        ).result.findings
        assert [t.amount for t in table_parsed.transactions] == [500]
        assert table_parsed.foreign_balances == ()
        assert table_parsed.skipped_foreign_txn_count == 1
        assert len(table_findings) == 1
        assert table_findings[0].blocking is False


class TestIssue281ClosingDate:
    """#281: the 帳單結帳日 label is a bitmap; only its value is in the text layer.

    The closing date opens the page-1 line that ends with
    ``<cash advance> / <credit limit> 元``, under the minimum-payment line.
    """

    _CLOSING_LINE = "2026/11/21 12,345 / 123,456 元"

    def _parse_with_closing_line(self, closing_line: str):
        text = ESUN_2026_OCT_REPORTER_TEXT.replace(
            self._CLOSING_LINE, closing_line
        ).replace("無需繳款", "免郵寄")
        return _parse_synthetic_text(_make_parser(), text)

    def test_closing_date_read_from_cash_advance_line(self):
        cases = [
            ("gregorian", "2026/11/21 12,345 / 123,456 元"),
            ("roc", "115/11/21 12,345 / 123,456 元"),
            (
                "pdftotext-layout",
                "                       2026/11/21                     "
                "12,345 / 123,456 元",
            ),
            ("no-spaces", "2026/11/21 12,345/123,456元"),
        ]
        for label, closing_line in cases:
            result = self._parse_with_closing_line(closing_line)
            assert result.closing_date == date(2026, 11, 21), f"case {label!r}: closing"
            assert result.due_date == date(2026, 12, 7), f"case {label!r}: due"

    def test_closing_date_none_when_missing_or_outside_due_date_window(self):
        cases = [
            ("missing", ""),
            ("after-due-date", "2026/12/08 12,345 / 123,456 元"),
            ("too-early", "2026/09/01 12,345 / 123,456 元"),
        ]
        for label, closing_line in cases:
            result = self._parse_with_closing_line(closing_line)
            assert result.closing_date is None, (
                f"case {label!r}: got {result.closing_date}"
            )


class TestIssue286TransactionYear:
    """#286: billing month M closes in month M+1, so M+1 dates are not last year's."""

    @staticmethod
    def _parse(
        billing_month: str,
        due: str,
        closing: str | None,
        rows: list[str],
        *,
        total: str = "8,888",
        tables: list[list[list[str]]] | None = None,
    ):
        lines = [
            "玉山 信用卡帳單",
            f"這是您 {billing_month} 信用卡帳單",
            f"{due} 8.88%",
            *([f"{closing} 20,000 / 200,000 元"] if closing else []),
            "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
            f"TWD 0 {total} {total} 0",
            f"本期應繳總金額： TWD {total}",
            *rows,
        ]
        page = make_mock_page("\n".join(lines), tables=tables)
        return _make_parser().parse(make_statement_pages(page))

    @staticmethod
    def _dates(result) -> list[tuple[date, date | None]]:
        return [(t.trans_date, t.posting_date) for t in result.transactions]

    def test_month_after_billing_month_stays_in_statement_year(self):
        rows = [
            "11/20 11/22 MERCHANT_A TWD 250",
            "11/28 12/02 MERCHANT_B TWD 500",
            "12/05 12/08 MERCHANT_C TWD 1,000",
            "12/05 自動轉帳繳款 TWD -7,777",
        ]
        expected = [
            (date(2031, 11, 20), date(2031, 11, 22)),
            (date(2031, 11, 28), date(2031, 12, 2)),
            (date(2031, 12, 5), date(2031, 12, 8)),
            (date(2031, 12, 5), None),
        ]
        for total in ("8,888", "0"):
            for closing in ("2031/12/19", None):
                result = self._parse(
                    "2031年11月", "2032/01/05", closing, rows, total=total
                )
                assert self._dates(result) == expected, (
                    f"case total={total!r}, closing={closing!r}"
                )

    def test_year_boundary_statements_and_installment_previous_year(self):
        for closing in ("2032/01/19", None):
            dec_result = self._parse(
                "2031年12月",
                "2032/02/05",
                closing,
                ["12/28 01/02 MERCHANT_A TWD 250", "01/05 01/08 MERCHANT_B TWD 500"],
            )
            assert self._dates(dec_result) == [
                (date(2031, 12, 28), date(2032, 1, 2)),
                (date(2032, 1, 5), date(2032, 1, 8)),
            ], f"case dec/closing={closing!r}"

        for closing in ("2032/02/19", None):
            jan_result = self._parse(
                "2032年01月",
                "2032/03/05",
                closing,
                ["12/30 02/02 MERCHANT_A TWD 250"],
            )
            assert self._dates(jan_result) == [
                (date(2031, 12, 30), date(2032, 2, 2))
            ], f"case jan/closing={closing!r}"

        inst_result = self._parse(
            "2031年11月",
            "2032/01/05",
            "2031/12/19",
            ["12/25 12/19 MERCHANT_A 分12期之第12期 TWD 12,000 TWD 1,000"],
        )
        assert self._dates(inst_result) == [(date(2030, 12, 25), date(2031, 12, 19))]

    def test_table_rows_use_the_closing_month(self):
        for closing in ("2031/12/19", None):
            result = self._parse(
                "2031年11月",
                "2032/01/05",
                closing,
                [],
                tables=[
                    [
                        ESUN_TABLE_HEADER_ROW,
                        ["11/28", "12/02", "1234", "MERCHANT_A", "500"],
                    ]
                ],
            )
            assert self._dates(result) == [(date(2031, 11, 28), date(2031, 12, 2))], (
                f"case table/closing={closing!r}"
            )
