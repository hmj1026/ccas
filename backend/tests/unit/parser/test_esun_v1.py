"""EsunV1Parser unit tests.

Tests internal methods (_identify, _extract_summary, _extract_transactions)
using text fixtures, not real PDFs.
"""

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


# -- _identify tests --


class TestIdentify:
    def test_identifies_esun_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(make_statement_pages(make_mock_page(ESUN_FIRST_PAGE_TEXT)))
            is True
        )

    def test_rejects_non_esun_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(ESUN_NON_ESUN_PAGE_TEXT))
            )
            is False
        )

    def test_rejects_empty_text(self):
        parser = _make_parser()
        assert parser.can_parse(make_statement_pages(make_mock_page(""))) is False

    def test_rejects_partial_match(self):
        parser = _make_parser()
        assert (
            parser.can_parse(make_statement_pages(make_mock_page("玉山銀行 一般服務")))
            is False
        )


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_billing_month_total_due_date(self):
        parser = _make_parser()
        page = make_mock_page(ESUN_FIRST_PAGE_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == EXPECTED_ESUN_BILLING_MONTH
        assert result.total_amount == EXPECTED_ESUN_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_ESUN_DUE_DATE

    def test_raises_on_missing_due_date(self):
        parser = _make_parser()
        page = make_mock_page(ESUN_SUMMARY_MISSING_DUE_DATE_TEXT)

        with pytest.raises(ParseError, match="繳費截止日"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_total_amount(self):
        parser = _make_parser()
        page = make_mock_page(ESUN_SUMMARY_MISSING_TOTAL_TEXT)

        with pytest.raises(ParseError, match="應繳總額"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_billing_month(self):
        parser = _make_parser()
        text = "玉山銀行 信用卡帳單\n繳費截止日：2026/04/15\n本期應繳總額：NT$ 100\n"
        page = make_mock_page(text)

        with pytest.raises(ParseError, match="帳單月份"):
            parse_fixture_result(parser, [page])


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [ESUN_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_basic_transactions(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(ESUN_TRANSACTION_ROWS)

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 3
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 350
        assert txns[0].trans_date == date(2026, 3, 1)
        assert txns[0].posting_date == date(2026, 3, 3)
        assert txns[0].card_last4 == "4567"

    def test_extracts_transaction_with_comma_amount(self):
        parser = _make_parser()
        pages = self._make_pages_with_table([ESUN_TRANSACTION_ROWS[1]])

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
        table1 = [ESUN_TABLE_HEADER_ROW, ESUN_TRANSACTION_ROWS[0]]
        table2 = [ESUN_TABLE_HEADER_ROW, ESUN_TRANSACTION_ROWS[1]]
        page1 = make_mock_page("", tables=[table1])
        page2 = make_mock_page("", tables=[table2])

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page1, page2]), 2026, 3
        )

        assert len(txns) == 2

    def test_3_column_table_fallback(self):
        """Minimal 3-column table: trans_date, merchant, amount."""
        parser = _make_parser()
        header = ["交易日", "交易說明", "金額"]
        rows = [["03/01", "全家便利商店", "350"]]
        table = [header, *rows]
        page = make_mock_page("", tables=[table])

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 350
        assert txns[0].posting_date is None
        assert txns[0].card_last4 is None

    def test_text_line_extraction_fallback(self):
        """When no tables exist, fall back to text line parsing."""
        parser = _make_parser()
        text = (
            "交易明細\n"
            "2026/03/01  2026/03/03  全家便利商店  350\n"
            "2026/03/08  2026/03/10  蝦皮購物  1280\n"
        )
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 2
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].amount == 350
        assert txns[0].posting_date == date(2026, 3, 3)

    def test_simple_text_line_extraction(self):
        """Simple format: date merchant amount (no posting date)."""
        parser = _make_parser()
        text = "2026/03/01  全家便利商店  350\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].merchant == "全家便利商店"
        assert txns[0].posting_date is None

    def test_real_format_refund_by_merchant_keyword_is_negative(self):
        """Refund row keyed only by merchant wording (no minus sign) → negative.

        Regression: 退款/沖銷 rows posted as positive amounts were recorded as
        expenses instead of credits.
        """
        parser = _make_parser()
        text = "03/09 退款-某連鎖商店 TWD 500\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].amount == -500

    def test_table_parenthesized_amount_is_negative(self):
        """Accounting-style (500) amount cell → -500 (was silently dropped)."""
        parser = _make_parser()
        header = ["交易日", "交易說明", "金額"]
        rows = [["03/01", "某商店退貨沖銷", "(500)"]]
        table = [header, *rows]
        page = make_mock_page("", tables=[table])

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].amount == -500

    def test_payment_negative_row_not_double_negated(self):
        """Already-negative payment rows (non-refund merchant) stay as-is."""
        parser = _make_parser()
        text = "03/09 感謝您辦理本行自動轉帳繳款 TWD -10,615\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].amount == -10615


# -- ROC date support tests --


class TestRocDateSupport:
    def test_roc_billing_month(self):
        parser = _make_parser()
        text = (
            "玉山銀行 信用卡帳單\n"
            "115年03月份帳單\n"
            "繳費截止日：2026/04/15\n"
            "本期應繳總額：NT$ 100\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == "2026-03"

    def test_roc_due_date(self):
        parser = _make_parser()
        text = (
            "玉山銀行 信用卡帳單\n"
            "2026年03月份帳單\n"
            "繳費截止日：115/04/15\n"
            "本期應繳總額：NT$ 100\n"
        )
        page = make_mock_page(text)

        result = parse_fixture_result(parser, [page])

        assert result.due_date == date(2026, 4, 15)


# -- can_parse tests --


class TestCanParse:
    def test_can_parse_returns_true_for_esun(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(ESUN_FIRST_PAGE_TEXT)
        assert parser.can_parse(make_statement_pages(mock_page)) is True

    def test_can_parse_returns_false_for_non_esun(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(ESUN_NON_ESUN_PAGE_TEXT)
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

        table = [ESUN_TABLE_HEADER_ROW, *ESUN_TRANSACTION_ROWS]
        mock_page = make_mock_page(ESUN_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "ESUN"
        assert result.billing_month == EXPECTED_ESUN_BILLING_MONTH
        assert result.total_amount == EXPECTED_ESUN_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_ESUN_DUE_DATE
        assert len(result.transactions) == 3

    def test_reporter_sample_parses_with_footnote(self):
        result = _parse_synthetic_text(_make_parser(), ESUN_2026_OCT_REPORTER_TEXT)

        assert result.billing_month == "2026-10"
        assert result.due_date == date(2026, 12, 7)
        assert result.total_amount == 12345

    def test_notice_threshold_does_not_replace_positive_summary_total(self):
        text = _reporter_text_with_notice_threshold("TWD 0 1,500 1,500 100", "")

        result = _parse_synthetic_text(_make_parser(), text)

        assert result.total_amount == 1500

    def test_negative_summary_total_with_notice_parses_instead_of_skipping(self):
        from ccas.parser.banks.esun_v1 import _ESUN_TOTAL_AMOUNT_EXTRACTORS
        from ccas.parser.bill_summary import SummarySource, first_value

        text = _reporter_text_with_notice_threshold(
            "TWD 0 -63 -63 0", "本期應繳總金額： TWD -63"
        )
        source = SummarySource(text, text, text)

        assert first_value(_ESUN_TOTAL_AMOUNT_EXTRACTORS, source) == -63
        table_only_text = text.replace("本期應繳總金額： TWD -63", "")
        table_only_source = SummarySource(
            table_only_text, table_only_text, table_only_text
        )
        assert first_value(_ESUN_TOTAL_AMOUNT_EXTRACTORS, table_only_source) == -63

        result = _parse_synthetic_text(_make_parser(), text)
        assert result.total_amount == -63
        assert result.statement_balance is not None
        assert result.statement_balance.carried_balance == 0
        assert result.statement_balance.new_charges == -63

    def test_notice_threshold_without_summary_total_raises_missing_total_error(self):
        from ccas.parser.banks.esun_v1 import _ESUN_TOTAL_AMOUNT_EXTRACTORS
        from ccas.parser.bill_summary import SummarySource, first_value

        notice = (
            "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，"
            "將以「郵簡專函」方式寄送帳單。"
        )
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "2026/12/07 7.88%",
                "本期應繳總金額： 新台幣 5,000",
                notice,
            ]
        )
        source = SummarySource(text, text, text)

        assert first_value(_ESUN_TOTAL_AMOUNT_EXTRACTORS, source) is None
        with pytest.raises(ParseError, match="應繳總額") as exc_info:
            _parse_synthetic_text(_make_parser(), text)
        assert "zero-balance" not in str(exc_info.value)

    def test_legacy_labeled_total_format_still_parses(self):
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "繳費截止日：2026/12/07",
                "本期應繳總額：NT$ 12,345",
            ]
        )

        result = _parse_synthetic_text(_make_parser(), text)

        assert result.total_amount == 12345

    def test_legacy_fallback_does_not_accept_unanchored_negative_amount(self):
        from ccas.parser.banks.esun_v1 import _RE_TOTAL_AMOUNT

        assert _RE_TOTAL_AMOUNT.search("應繳金額-500") is None

    def test_real_labeled_summary_accepts_unicode_minus(self):
        from ccas.parser.banks.esun_v1 import _ESUN_TOTAL_AMOUNT_EXTRACTORS
        from ccas.parser.bill_summary import SummarySource, first_value

        source = SummarySource("本期應繳總金額： TWD −63")

        assert first_value(_ESUN_TOTAL_AMOUNT_EXTRACTORS, source) == -63

        table_text = (
            "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額\n"
            "TWD 0 −63 −63 0"
        )
        table_source = SummarySource(table_text)

        assert first_value(_ESUN_TOTAL_AMOUNT_EXTRACTORS, table_source) == -63

    @pytest.mark.parametrize(
        ("summary_row", "expected_total"),
        [
            ("TWD 1,000 12,345 13,345 1,234", 13345),
            ("TWD 1,234,567 2 1,234,569 100", 1234569),
        ],
    )
    def test_total_uses_summary_table_total_due_column_when_label_is_missing(
        self, summary_row, expected_total
    ):
        text = ESUN_2026_OCT_REPORTER_TEXT.replace(
            "TWD 0 12,345 12,345 1,234", summary_row
        ).replace("本期應繳總金額： TWD 12,345\n", "")

        result = _parse_synthetic_text(_make_parser(), text)

        assert result.total_amount == expected_total

    def test_summary_table_accepts_negative_previous_balance(self):
        text = ESUN_2026_OCT_REPORTER_TEXT.replace(
            "TWD 0 12,345 12,345 1,234", "TWD -500 1,000 500 100"
        ).replace("本期應繳總金額： TWD 12,345\n", "")

        result = _parse_synthetic_text(_make_parser(), text)

        assert result.total_amount == 500

    def test_zero_total_without_transactions_raises_zero_balance_parse_error(self):
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "2026/12/07 7.88%",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 0 0 0",
                "本期應繳總金額： TWD 0",
            ]
        )

        from ccas.parser.zero_balance import ZeroBalanceStatement

        with pytest.raises(ZeroBalanceStatement, match="zero-balance historical bill"):
            _parse_synthetic_text(_make_parser(), text)

    def test_zero_total_without_due_date_and_without_transactions_raises_zero_balance(
        self,
    ):
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 2026年10月 信用卡帳單",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 0 0 0",
                "JPY 0.00 0.00 0.00 0.00",
                "本期應繳總金額： TWD 0",
            ]
        )

        from ccas.parser.zero_balance import ZeroBalanceStatement

        with pytest.raises(ZeroBalanceStatement, match="zero-balance historical bill"):
            _parse_synthetic_text(_make_parser(), text)

    def test_footnote_without_extractable_total_does_not_raise_zero_balance(
        self,
    ):
        text = (
            "這是您 2026年10月 信用卡帳單\n"
            "※紙本帳單當期臺幣應繳總金額為「無需繳款」或「1,234元（含）以下」，將以郵簡專函寄送。"
        )

        with pytest.raises(ParseError, match="帳單摘要缺失") as exc_info:
            _parse_synthetic_text(_make_parser(), text)
        assert "zero-balance" not in str(exc_info.value)

    @pytest.mark.parametrize(
        ("due_line", "expected_due_date"),
        [
            ("115/04/07 7.88%", date(2026, 4, 7)),
            ("2026/12/07 7.88%", date(2026, 12, 7)),
        ],
    )
    def test_parse_accepts_roc_and_gregorian_unlabeled_due_dates(
        self, due_line, expected_due_date
    ):
        text = ESUN_2026_OCT_REPORTER_TEXT.replace(
            "2026/12/07 7.88%", due_line
        ).replace("無需繳款", "免郵寄")

        result = _parse_synthetic_text(_make_parser(), text)

        assert result.due_date == expected_due_date

    def test_installment_and_refund_rows_parse_correct_amount_and_merchant(self):
        result = _parse_synthetic_text(
            _make_parser(), ESUN_2026_OCT_REPORTER_TEXT.replace("無需繳款", "免郵寄")
        )

        installment = next(txn for txn in result.transactions if txn.amount == 1234)
        refund = next(txn for txn in result.transactions if txn.amount == -1234)
        payment = next(
            txn
            for txn in result.transactions
            if txn.merchant == "感謝您辦理本行自動轉帳繳款！"
        )

        assert len(result.transactions) == 3
        assert "TWD 12,345" not in installment.merchant
        assert installment.merchant == "蘋果電腦－台灣－ＥＣ－分期 分12期之第12期"
        assert refund.merchant == "e point折抵消費"
        assert payment.amount == -12345


# -- Real PDF format tests (ROC year + TWD prefix + multi-page identify) --


class TestRealPdfFormat:
    def test_identify_spans_all_pages(self):
        parser = _make_parser()
        # page 0 lacks "玉山銀行"; only last page has it
        combined = ESUN_REAL_PAGE0_TEXT + "\n" + ESUN_REAL_PAGE2_TEXT
        assert parser.can_parse(make_statement_pages(make_mock_page(combined))) is True

    def test_identify_rejects_without_keywords(self):
        parser = _make_parser()
        assert (
            parser.can_parse(make_statement_pages(make_mock_page("無關文字"))) is False
        )

    def test_extract_summary_roc_year_no_label(self):
        parser = _make_parser()
        page0 = make_mock_page(ESUN_REAL_PAGE0_TEXT)
        page1 = make_mock_page(ESUN_REAL_PAGE1_TEXT)
        page2 = make_mock_page(ESUN_REAL_PAGE2_TEXT)

        result = parse_fixture_result(
            parser, cast(list[StatementPage], [page0, page1, page2])
        )

        assert result.billing_month == EXPECTED_ESUN_REAL_BILLING_MONTH
        assert result.total_amount == EXPECTED_ESUN_REAL_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_ESUN_REAL_DUE_DATE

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


class TestIssue213TrailingMarkerAndJpySection:
    @pytest.mark.parametrize(
        ("line", "expected_amount"),
        [
            ("10/26 10/29 家樂福量販店－自助 TWD 404 A", 404),
            ("11/17 11/20 優食－便當店 TWD 1,705 A", 1705),
            ("11/01 11/05 連加＊商店甲 TWD 214", 214),
            ("11/21 11/21 卡一般消費１％現金回饋 TWD -16", -16),
        ],
    )
    def test_twd_row_with_optional_trailing_marker(self, line, expected_amount):
        parser = _make_parser()
        page = make_mock_page(line)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2025, 11
        )

        assert [t.amount for t in txns] == [expected_amount]

    def test_twd_page_reconciles_in_order(self):
        parser = _make_parser()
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
        page = make_mock_page(page_text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2025, 11
        )

        assert [t.amount for t in txns] == [404, 214, -16, 1705]
        assert sum(t.amount for t in txns) == 2307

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
        for msg in warnings:
            assert "KFC" not in msg
            assert "SHOP" not in msg


class TestIssue239ZeroBalanceAndMultiCurrency:
    def test_parse_esun_summary_currency_rows_extracts_twd_and_foreign(self):
        from ccas.parser.banks.esun_v1 import (
            EsunSummaryCurrencyRow,
            parse_esun_summary_currency_rows,
        )

        text = "\n".join(
            [
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 −63 −63 0",
                "JPY 0.00 6,000.00 6,000.00 3,500.00",
                "USD -10.50 25.00 14.50 5.00",
                "TWD 0 −63 −63 0",
            ]
        )

        rows = parse_esun_summary_currency_rows(text)

        assert rows == (
            EsunSummaryCurrencyRow(
                currency="TWD",
                carried_balance=Decimal("0"),
                new_charges=Decimal("-63"),
                total_due=Decimal("-63"),
                min_payment=Decimal("0"),
            ),
            EsunSummaryCurrencyRow(
                currency="JPY",
                carried_balance=Decimal("0.00"),
                new_charges=Decimal("6000.00"),
                total_due=Decimal("6000.00"),
                min_payment=Decimal("3500.00"),
            ),
            EsunSummaryCurrencyRow(
                currency="USD",
                carried_balance=Decimal("-10.50"),
                new_charges=Decimal("25.00"),
                total_due=Decimal("14.50"),
                min_payment=Decimal("5.00"),
            ),
        )

    def test_twd_zero_with_nonzero_jpy_is_captured_without_transitional_finding(
        self,
    ):
        parser = _make_parser()
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，將以「郵簡專函」方式寄送帳單。",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 0 0 0",
                "JPY 0.00 6,000.00 6,000.00 3,500.00",
                "本期應繳總金額： TWD 0",
                "本期應繳總金額： JPY 6,000.00",
            ]
        )

        parsed = _parse_synthetic_text(parser, text)
        assessment = assess_parse_result(
            parsed, method="rules", bank_checks=parser.quality_checks
        )
        finalized = assessment.result

        assert parsed.total_amount == 0
        assert parsed.foreign_balances == (
            ForeignCurrencyBalance(
                currency="JPY",
                total_amount=Decimal("6000.00"),
                min_payment=Decimal("3500.00"),
            ),
        )
        assert assessment.result.findings == ()
        assert finalized.needs_review is False
        assert finalized.review_reasons == ()
        assert assessment.acceptable is True

    def test_twd_overpayment_with_nonzero_jpy_captures_foreign_balances_cleanly(
        self,
    ):
        parser = _make_parser()
        text = "\n".join(
            [
                "玉山 信用卡帳單",
                "這是您 114年11月 信用卡帳單",
                "2025/12/07 7.88%",
                "※紙本帳單當期臺幣應繳總金額為「無需繳款」或應繳總金額999元以下者，將以「郵簡專函」方式寄送帳單。",
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 -63 -63 0",
                "JPY 0.00 6,000.00 6,000.00 3,500.00",
                "本期應繳總金額： TWD -63",
                "11/21 11/21 現金回饋折抵 TWD -63",
            ]
        )

        parsed = _parse_synthetic_text(parser, text)
        assessment = assess_parse_result(
            parsed, method="rules", bank_checks=parser.quality_checks
        )
        finalized = assessment.result

        assert parsed.total_amount == -63
        assert parsed.foreign_balances == (
            ForeignCurrencyBalance(
                currency="JPY",
                total_amount=Decimal("6000.00"),
                min_payment=Decimal("3500.00"),
            ),
        )
        assert assessment.result.findings == ()
        assert finalized.parse_confidence == 1.0
        assert finalized.needs_review is False
        assert finalized.review_reasons == ()
        assert assessment.acceptable is True

    def test_foreign_transactions_without_foreign_summary_row_emit_non_blocking_finding(
        self,
    ):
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
        findings = assessment.result.findings
        assert len(findings) == 1
        assert findings[0] == QualityFinding(findings[0].reason, blocking=False)
        assert finalized.needs_review is True
        assert finalized.review_reasons == (findings[0].reason,)
        assert finalized.findings[0].blocking is False
        assert assessment.acceptable is True

    def test_twd_zero_with_netting_transactions_is_persisted_not_skipped(self):
        parser = _make_parser()
        text = "\n".join(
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

        parsed = _parse_synthetic_text(parser, text)
        assessment = assess_parse_result(
            parsed, method="rules", bank_checks=parser.quality_checks
        )
        finalized = assessment.result

        assert parsed.total_amount == 0
        assert [t.amount for t in parsed.transactions] == [500, -500]
        assert finalized.needs_review is False
        assert assessment.acceptable is True

    def test_twd_zero_with_payment_row_is_persisted_not_skipped(self):
        parser = _make_parser()
        text = "\n".join(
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

        parsed = _parse_synthetic_text(parser, text)
        assessment = assess_parse_result(
            parsed, method="rules", bank_checks=parser.quality_checks
        )
        finalized = assessment.result

        assert parsed.total_amount == 0
        assert len(parsed.transactions) == 1
        assert finalized.needs_review is False
        assert assessment.acceptable is True

    def test_zero_summary_with_foreign_transactions_only_is_not_skipped(self):
        parser = _make_parser()
        text = "\n".join(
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

        parsed = _parse_synthetic_text(parser, text)

        assert parsed.total_amount == 0
        assert not any(
            "外幣交易明細" in f.reason
            for f in assess_parse_result(parsed, method="rules").result.findings
        )

    def test_conflicting_duplicate_currency_summary_rows_are_excluded(self):
        from ccas.parser.banks.esun_v1 import (
            EsunSummaryCurrencyRow,
            parse_esun_summary_currency_rows,
        )

        text = "\n".join(
            [
                "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
                "TWD 0 500 500 500",
                "JPY 0.00 6,000.00 6,000.00 3,500.00",
                "JPY 0.00 7,000.00 7,000.00 3,500.00",
                "USD 0.00 12.34 12.34 5.00",
                "USD 0.00 12.34 12.34 5.00",
            ]
        )

        rows = parse_esun_summary_currency_rows(text)

        assert rows == (
            EsunSummaryCurrencyRow(
                currency="TWD",
                carried_balance=Decimal("0"),
                new_charges=Decimal("500"),
                total_due=Decimal("500"),
                min_payment=Decimal("500"),
            ),
            EsunSummaryCurrencyRow(
                currency="USD",
                carried_balance=Decimal("0.00"),
                new_charges=Decimal("12.34"),
                total_due=Decimal("12.34"),
                min_payment=Decimal("5.00"),
            ),
        )

    def test_table_parsed_transactions_still_count_foreign_txn_lines(self):
        parser = _make_parser()
        text = "\n".join(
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
        page = make_mock_page(text, tables=[table])

        parsed = parser.parse(make_statement_pages(page))
        findings = assess_parse_result(parsed, method="rules").result.findings

        assert [t.amount for t in parsed.transactions] == [500]
        assert parsed.foreign_balances == ()
        assert parsed.skipped_foreign_txn_count == 1
        assert len(findings) == 1
        assert findings[0].blocking is False


def test_zero_balance_precedes_statement_balance_integer_conversion() -> None:
    import sys

    oversized = "9" * (sys.get_int_max_str_digits() + 1)
    text = "\n".join(
        [
            "玉山 信用卡帳單",
            "這是您 2026年10月 信用卡帳單",
            "2026/12/07 7.88%",
            "繳款幣別 上期未繳餘額 本期新增款項 本期應繳總金額 本期最低應繳金額",
            f"TWD {oversized} -{oversized} 0 0",
            "本期應繳總金額： TWD 0",
        ]
    )
    from ccas.parser.zero_balance import ZeroBalanceStatement

    with pytest.raises(ZeroBalanceStatement, match="zero-balance historical bill"):
        _parse_synthetic_text(_make_parser(), text)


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

    @pytest.mark.parametrize(
        "closing_line",
        [
            "2026/11/21 12,345 / 123,456 元",
            "115/11/21 12,345 / 123,456 元",
            "                       2026/11/21                     12,345 / 123,456 元",
            "2026/11/21 12,345/123,456元",
        ],
        ids=["gregorian", "roc", "pdftotext-layout", "no-spaces"],
    )
    def test_closing_date_read_from_cash_advance_line(self, closing_line):
        result = self._parse_with_closing_line(closing_line)

        assert result.closing_date == date(2026, 11, 21)
        assert result.due_date == date(2026, 12, 7)

    def test_closing_date_is_none_without_cash_advance_line(self):
        result = self._parse_with_closing_line("")

        assert result.closing_date is None

    @pytest.mark.parametrize(
        "closing_line",
        [
            "2026/12/08 12,345 / 123,456 元",
            "2026/09/01 12,345 / 123,456 元",
        ],
        ids=["after-due-date", "too-early"],
    )
    def test_closing_date_outside_due_date_window_is_none(self, closing_line):
        result = self._parse_with_closing_line(closing_line)

        assert result.closing_date is None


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

    @pytest.mark.parametrize("total", ["8,888", "0"], ids=["amount-due", "zero-total"])
    @pytest.mark.parametrize("closing", ["2031/12/19", None], ids=["closing", "none"])
    def test_month_after_billing_month_stays_in_statement_year(self, closing, total):
        result = self._parse(
            "2031年11月",
            "2032/01/05",
            closing,
            [
                "11/20 11/22 MERCHANT_A TWD 250",
                "11/28 12/02 MERCHANT_B TWD 500",
                "12/05 12/08 MERCHANT_C TWD 1,000",
                "12/05 自動轉帳繳款 TWD -7,777",
            ],
            total=total,
        )

        assert self._dates(result) == [
            (date(2031, 11, 20), date(2031, 11, 22)),
            (date(2031, 11, 28), date(2031, 12, 2)),
            (date(2031, 12, 5), date(2031, 12, 8)),
            (date(2031, 12, 5), None),
        ]

    @pytest.mark.parametrize("closing", ["2032/01/19", None], ids=["closing", "none"])
    def test_december_statement_puts_january_in_next_year(self, closing):
        result = self._parse(
            "2031年12月",
            "2032/02/05",
            closing,
            ["12/28 01/02 MERCHANT_A TWD 250", "01/05 01/08 MERCHANT_B TWD 500"],
        )

        assert self._dates(result) == [
            (date(2031, 12, 28), date(2032, 1, 2)),
            (date(2032, 1, 5), date(2032, 1, 8)),
        ]

    @pytest.mark.parametrize("closing", ["2032/02/19", None], ids=["closing", "none"])
    def test_january_statement_keeps_december_in_previous_year(self, closing):
        result = self._parse(
            "2032年01月",
            "2032/03/05",
            closing,
            ["12/30 02/02 MERCHANT_A TWD 250"],
        )

        assert self._dates(result) == [(date(2031, 12, 30), date(2032, 2, 2))]

    def test_installment_purchase_day_after_closing_day_is_previous_year(self):
        result = self._parse(
            "2031年11月",
            "2032/01/05",
            "2031/12/19",
            ["12/25 12/19 MERCHANT_A 分12期之第12期 TWD 12,000 TWD 1,000"],
        )

        assert self._dates(result) == [(date(2030, 12, 25), date(2031, 12, 19))]

    @pytest.mark.parametrize("closing", ["2031/12/19", None], ids=["closing", "none"])
    def test_table_rows_use_the_closing_month(self, closing):
        result = self._parse(
            "2031年11月",
            "2032/01/05",
            closing,
            [],
            tables=[
                [ESUN_TABLE_HEADER_ROW, ["11/28", "12/02", "1234", "MERCHANT_A", "500"]]
            ],
        )

        assert self._dates(result) == [(date(2031, 11, 28), date(2031, 12, 2))]
