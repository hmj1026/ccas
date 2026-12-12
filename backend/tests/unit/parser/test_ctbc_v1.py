"""CtbcV1Parser unit tests.

Tests internal methods (_identify, _extract_summary, _extract_transactions)
using text fixtures, not real PDFs.
"""

import re
from datetime import date
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from ccas.parser.banks.ctbc_v1 import (
    _RE_TRANSACTION_LINE_ROC,
    CtbcV1Parser,
    _is_non_transaction_merchant,
)
from ccas.parser.base import ParseError
from ccas.parser.pages import StatementPage
from ccas.parser.refund_utils import is_refund_merchant
from ccas.parser.result import (
    AdvisoryReason,
    ParseResult,
    QualityFinding,
    apply_quality_findings,
)

from .conftest import (
    CTBC_FIRST_PAGE_TEXT,
    CTBC_GARBLED_TEXT,
    CTBC_INSTALLMENT_ROW,
    CTBC_NON_CTBC_PAGE_TEXT,
    CTBC_ROC_FIRST_PAGE_TEXT,
    CTBC_ROC_PAYMENT_PAGE_TEXT,
    CTBC_ROC_TXN_PAGE_TEXT,
    CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT,
    CTBC_ROC_ZERO_BALANCE_TXN_PAGE_TEXT,
    CTBC_SUMMARY_MISSING_DUE_DATE_TEXT,
    CTBC_SUMMARY_MISSING_TOTAL_TEXT,
    CTBC_TABLE_HEADER_ROW,
    CTBC_TRANSACTION_ROWS,
    EXPECTED_BILLING_MONTH,
    EXPECTED_DUE_DATE,
    EXPECTED_ROC_BILLING_MONTH,
    EXPECTED_ROC_DUE_DATE,
    EXPECTED_ROC_TOTAL_AMOUNT,
    EXPECTED_TOTAL_AMOUNT,
    make_mock_page,
    make_statement_pages,
    parse_fixture_result,
    parse_fixture_transactions,
)


def _make_parser():
    """Import and instantiate CtbcV1Parser (deferred import)."""
    from ccas.parser.banks.ctbc_v1 import CtbcV1Parser

    return CtbcV1Parser()


def _parse_mock_pages(*pages: StatementPage):
    parser = _make_parser()
    return parser.parse(make_statement_pages(*pages))


def _parse_text_pages(*page_texts: str):
    return _parse_mock_pages(*(make_mock_page(text) for text in page_texts))


def _assert_unreadable_quality_finding(result: ParseResult, count: int) -> None:
    findings = CtbcV1Parser().quality_checks(result)
    if count == 0:
        assert findings == ()
        return

    assert findings == (
        QualityFinding(f"CTBC 有 {count} 筆交易的商家名稱無法辨識", blocking=False),
    )


def _set_roc_row_geometry(
    page: MagicMock,
    rows: list[tuple[str, str, str]],
    *,
    x_shifts: list[float] | None = None,
) -> None:
    positions: list[dict[str, float]] = []
    words: list[dict[str, str | float]] = []
    for row_index, (trans_date, posting_date, amount) in enumerate(rows):
        top = 100.0 + row_index * 20.0
        shift = x_shifts[row_index] if x_shifts is not None else 0.0
        positions.append({"top": top, "bottom": top + 12.0})
        words.extend(
            [
                {
                    "text": trans_date,
                    "x0": 10.0,
                    "x1": 40.0,
                    "top": top + 2.0,
                    "bottom": top + 10.0,
                },
                {
                    "text": posting_date,
                    "x0": 50.0,
                    "x1": 80.0 + shift,
                    "top": top + 2.0,
                    "bottom": top + 10.0,
                },
                {
                    "text": amount,
                    "x0": 130.0 + 2 * shift,
                    "x1": 145.0 + 2 * shift,
                    "top": top + 2.0,
                    "bottom": top + 10.0,
                },
                {
                    "text": "6713",
                    "x0": 155.0,
                    "x1": 175.0,
                    "top": top + 2.0,
                    "bottom": top + 10.0,
                },
                {
                    "text": "TW",
                    "x0": 180.0,
                    "x1": 195.0,
                    "top": top + 2.0,
                    "bottom": top + 10.0,
                },
            ]
        )
    page.search.return_value = positions
    page.words.return_value = words
    page.bbox = (0, 0, 595, 842)
    rendered_image = MagicMock()
    rendered_image.width = 595
    rendered_image.height = 842
    page.to_image.return_value.original = rendered_image


def _bare_summary_page1(
    payment_line: str = "1,200 ( )",
    marker_line: str = "( ) 4,870 3.9%",
    intervening_lines: tuple[str, ...] = ("116/03",),
) -> str:
    lines = [
        "中國信託商業銀行 信用卡帳單",
        "帳單月份：2027年03月",
        "繳費截止日：2027/03/22",
        "本期應繳總額：NT$ 4,870",
        marker_line,
        *intervening_lines,
        payment_line,
    ]
    return "\n".join(lines)


_BARE_SUMMARY_ROW = "116/03/11 6,120 4,870 0 6,120 0 +4,870"
_BARE_TRANSACTION_PAGE = "\n".join(
    [
        _BARE_SUMMARY_ROW,
        "116/02/25 -6,120",
        "116/02/04 116/02/06 A 91 0000 TW",
    ]
)
_CTBC_UNREADABLE_MERCHANT_ROWS = "\n".join(
    [
        "116/02/04 116/02/06 91 0000 TW",
        "116/02/04 116/02/06 52 0000 TW",
        "116/02/06 116/02/08 188 0000 TW",
        "116/02/06 116/02/08 201 0000 TW",
        "116/02/08 116/02/10 63 0000 TW",
    ]
)


# -- _identify tests --


class TestIdentify:
    def test_identifies_ctbc_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(make_statement_pages(make_mock_page(CTBC_FIRST_PAGE_TEXT)))
            is True
        )

    def test_rejects_non_ctbc_statement(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(CTBC_NON_CTBC_PAGE_TEXT))
            )
            is False
        )

    def test_rejects_empty_text(self):
        parser = _make_parser()
        assert parser.can_parse(make_statement_pages(make_mock_page(""))) is False

    def test_rejects_partial_match(self):
        parser = _make_parser()
        assert (
            parser.can_parse(make_statement_pages(make_mock_page("中國信託 一般服務")))
            is False
        )


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_billing_month_total_due_date(self):
        parser = _make_parser()
        page = make_mock_page(CTBC_FIRST_PAGE_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == EXPECTED_BILLING_MONTH
        assert result.total_amount == EXPECTED_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_DUE_DATE
        # Labeled format carries an exact 繳費截止日 — not estimated.
        assert result.due_date_estimated is False

    def test_raises_on_missing_due_date(self):
        parser = _make_parser()
        page = make_mock_page(CTBC_SUMMARY_MISSING_DUE_DATE_TEXT)

        with pytest.raises(ParseError, match="繳費截止日"):
            parse_fixture_result(parser, [page])

    def test_raises_on_missing_total_amount(self):
        parser = _make_parser()
        page = make_mock_page(CTBC_SUMMARY_MISSING_TOTAL_TEXT)

        with pytest.raises(ParseError, match="應繳總額"):
            parse_fixture_result(parser, [page])


class TestBareSummaryMetadata:
    def test_extracts_bare_closing_date_and_minimum_payment(self):
        result = _parse_text_pages(
            _bare_summary_page1(),
            _BARE_TRANSACTION_PAGE,
            "$4,870( ) $1,200( )",
        )

        assert result.closing_date == date(2027, 3, 11)
        assert result.min_payment == 1200
        assert result.total_amount == 4870
        assert result.due_date == date(2027, 3, 22)
        assert len(result.transactions) == 1
        assert result.transactions[0].trans_date == date(2027, 2, 4)
        assert result.transactions[0].amount == 91

    def test_labelled_closing_date_keeps_precedence(self):
        page1 = _bare_summary_page1().replace(
            "本期應繳總額：NT$ 4,870",
            "本期應繳總額：NT$ 4,870\n帳單結帳日：2027/03/25",
        )

        result = _parse_text_pages(
            page1,
            _BARE_TRANSACTION_PAGE,
            "$4,870( ) $1,200( )",
        )

        assert result.closing_date == date(2027, 3, 25)

    def test_bare_closing_date_requires_matching_total(self):
        mismatched_row = _BARE_SUMMARY_ROW.removesuffix("+4,870") + "+4,871"

        result = _parse_text_pages(
            _bare_summary_page1(),
            mismatched_row,
            "$4,870( ) $1,200( )",
        )

        assert result.closing_date is None
        assert result.total_amount == 4870
        assert result.needs_review is False
        assert result.parse_confidence == 1.0

    def test_impossible_summary_date_does_not_block_later_matching_row(self):
        impossible_row = _BARE_SUMMARY_ROW.replace("116/03/11", "116/02/31")

        result = _parse_text_pages(
            _bare_summary_page1(),
            f"{impossible_row}\n{_BARE_SUMMARY_ROW}",
            "$4,870( ) $1,200( )",
        )

        assert result.closing_date == date(2027, 3, 11)

    @pytest.mark.parametrize(
        ("page1", "last_page"),
        [
            (_bare_summary_page1(marker_line=""), "$4,870( ) $1,200( )"),
            (_bare_summary_page1(payment_line="最低應繳"), "$4,870( ) $1,200( )"),
            (_bare_summary_page1(payment_line="4,900 ( )"), "$4,870( ) $4,900( )"),
            (_bare_summary_page1(), "$4,870( ) $1,201( )"),
            (
                _bare_summary_page1(marker_line="( ) 4,871 3.9%"),
                "$4,870( ) $1,200( )",
            ),
        ],
    )
    def test_invalid_minimum_payment_sources_leave_value_null(
        self, page1: str, last_page: str
    ):
        result = _parse_text_pages(page1, _BARE_TRANSACTION_PAGE, last_page)

        assert result.min_payment is None
        assert result.total_amount == 4870
        assert result.due_date == date(2027, 3, 22)
        assert result.needs_review is False
        assert result.parse_confidence == 1.0

    def test_minimum_payment_is_accepted_without_last_page_pair(self):
        result = _parse_text_pages(
            _bare_summary_page1(intervening_lines=()),
            _BARE_TRANSACTION_PAGE,
            "",
        )

        assert result.min_payment == 1200

    def test_minimum_payment_is_accepted_after_rate_month_line(self):
        result = _parse_text_pages(
            _bare_summary_page1(),
            _BARE_TRANSACTION_PAGE,
            "$4,870( ) $1,200( )",
        )

        assert result.min_payment == 1200

    def test_one_intervening_non_year_month_line_leaves_minimum_null(self):
        result = _parse_text_pages(
            _bare_summary_page1(intervening_lines=("116/03/11",)),
            _BARE_TRANSACTION_PAGE,
            "$4,870( ) $1,200( )",
        )

        assert result.min_payment is None

    def test_two_intervening_lines_leave_minimum_null(self):
        result = _parse_text_pages(
            _bare_summary_page1(intervening_lines=("116/03", "116/03")),
            _BARE_TRANSACTION_PAGE,
            "$4,870( ) $1,200( )",
        )

        assert result.min_payment is None

    def test_minimum_above_total_is_rejected_without_last_page_pair(self):
        result = _parse_text_pages(
            _bare_summary_page1(payment_line="4,900 ( )"),
            _BARE_TRANSACTION_PAGE,
            "",
        )

        assert result.min_payment is None

    def test_last_page_total_must_match_parsed_total(self):
        result = _parse_text_pages(
            _bare_summary_page1(),
            _BARE_TRANSACTION_PAGE,
            "$4,869( ) $1,200( )",
        )

        assert result.min_payment is None

    def test_one_page_statement_accepts_page1_minimum_without_pair(self):
        result = _parse_text_pages(_bare_summary_page1())

        assert result.min_payment == 1200
        assert result.total_amount == 4870


class TestUnreadableMerchant:
    def test_parse_uses_placeholder_and_reviews_unreadable_merchants(self, caplog):
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")
        result = _parse_text_pages(
            CTBC_ROC_FIRST_PAGE_TEXT,
            _CTBC_UNREADABLE_MERCHANT_ROWS,
        )

        assert len(result.transactions) == 5
        assert [item.trans_date for item in result.transactions] == [
            date(2027, 2, 4),
            date(2027, 2, 4),
            date(2027, 2, 6),
            date(2027, 2, 6),
            date(2027, 2, 8),
        ]
        assert [item.amount for item in result.transactions] == [91, 52, 188, 201, 63]
        assert [item.card_last4 for item in result.transactions] == ["0000"] * 5
        assert {item.merchant for item in result.transactions} == {"商家名稱無法辨識"}
        assert result.needs_review is False
        assert result.review_reasons == ()
        findings = CtbcV1Parser().quality_checks(result)
        assert all(finding.blocking is False for finding in findings)
        assert isinstance(
            apply_quality_findings(result, findings).review_reasons[0], AdvisoryReason
        )
        _assert_unreadable_quality_finding(result, 5)
        assert [
            record.getMessage()
            for record in caplog.records
            if "unreadable_count=" in record.getMessage()
        ] == [
            "CTBC transactions have unreadable merchants: "
            "unreadable_count=5 total_transaction_count=5"
        ]

    def test_labeled_empty_description_is_counted_for_review(self):
        page = make_mock_page(
            CTBC_FIRST_PAGE_TEXT,
            tables=[[CTBC_TABLE_HEADER_ROW, ["03/01", "03/03", "1234", "", "100"]]],
        )

        result = _parse_mock_pages(page)

        assert len(result.transactions) == 1
        assert result.transactions[0].merchant == "商家名稱無法辨識"
        _assert_unreadable_quality_finding(result, 1)

    def test_parse_replaces_only_empty_merchants_and_keeps_single_letter(self):
        result = _parse_text_pages(
            CTBC_ROC_FIRST_PAGE_TEXT,
            "116/02/04 116/02/06 A 91 0000 TW\n116/02/04 116/02/06 52 0000 TW",
        )

        assert len(result.transactions) == 2
        assert [item.merchant for item in result.transactions] == [
            "A",
            "商家名稱無法辨識",
        ]
        _assert_unreadable_quality_finding(result, 1)

    def test_parse_with_readable_merchants_needs_no_merchant_review(self):
        result = _parse_text_pages(
            CTBC_ROC_FIRST_PAGE_TEXT,
            "116/02/04 116/02/06 A 91 0000 TW",
        )

        assert len(result.transactions) == 1
        assert result.transactions[0].merchant == "A"
        assert result.needs_review is False
        assert result.review_reasons == ()
        findings = CtbcV1Parser().quality_checks(result)
        assert apply_quality_findings(result, findings).review_reasons == ()
        _assert_unreadable_quality_finding(result, 0)

    def test_ocr_recovers_missing_descriptions_and_crops_between_row_words(self):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n" + _CTBC_UNREADABLE_MERCHANT_ROWS
        )
        row_words = [
            ("116/02/04", "116/02/06", "91"),
            ("116/02/04", "116/02/06", "52"),
            ("116/02/06", "116/02/08", "188"),
            ("116/02/06", "116/02/08", "201"),
            ("116/02/08", "116/02/10", "63"),
        ]
        _set_roc_row_geometry(page, row_words)
        recognized_names = ["全中商店", "乙商店", "丙商店", "丁商店", "戊商店"]
        cleaned_names = ["全聯商店", "乙商店", "丙商店", "丁商店", "戊商店"]

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                side_effect=recognized_names,
            ) as ocr_text,
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == cleaned_names
        assert [item.amount for item in result.transactions] == [91, 52, 188, 201, 63]
        assert [item.card_last4 for item in result.transactions] == ["0000"] * 5
        assert [item.trans_date for item in result.transactions] == [
            date(2027, 2, 4),
            date(2027, 2, 4),
            date(2027, 2, 6),
            date(2027, 2, 6),
            date(2027, 2, 8),
        ]
        assert result.needs_review is False
        assert result.review_reasons == ()
        assert ocr_text.call_count == len(row_words)
        assert [
            call.args[0]
            for call in page.to_image.return_value.original.crop.call_args_list
        ] == [
            (80.0, 100.0 + i * 20.0, 130.0, 112.0 + i * 20.0)
            for i in range(len(row_words))
        ]

    def test_cell_ocr_renders_page_and_extracts_words_once_for_multiple_rows(self):
        rows = [
            "115/02/09 115/02/11 28 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
            "115/02/15 115/02/23 228 6713 TW",
        ]
        page = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows))
        _set_roc_row_geometry(
            page,
            [
                ("115/02/09", "115/02/11", "28"),
                ("115/02/12", "115/02/23", "75"),
                ("115/02/15", "115/02/23", "228"),
            ],
        )
        page.bbox = (0, 0, 595, 842)
        rendered_image = MagicMock()
        rendered_image.width = 595
        rendered_image.height = 842
        page.to_image.return_value.original = rendered_image

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                side_effect=["First", "Second", "Third"],
            ) as ocr_text,
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == [
            "First",
            "Second",
            "Third",
        ]
        assert ocr_text.call_count == 3
        page.to_image.assert_called_once_with(resolution=300)
        page.words.assert_called_once_with()

    def test_cell_geometry_without_row_words_logs_reason(self, caplog):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        _set_roc_row_geometry(page, [("115/02/09", "115/02/11", "28")])
        page.words.return_value = []
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True):
            result = _parse_mock_pages(page)

        assert result.transactions[0].merchant == "商家名稱無法辨識"
        assert [
            record.getMessage()
            for record in caplog.records
            if "reason=" in record.getMessage()
        ] == [
            "CTBC description-cell geometry unavailable: page=1 row=1 "
            "reason=no_row_words"
        ]

    def test_degenerate_cell_geometry_logs_reason(self, caplog):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        _set_roc_row_geometry(page, [("115/02/09", "115/02/11", "28")])
        page.words.return_value[2]["x0"] = 70.0
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True):
            result = _parse_mock_pages(page)

        assert result.transactions[0].merchant == "商家名稱無法辨識"
        assert [
            record.getMessage()
            for record in caplog.records
            if "reason=" in record.getMessage()
        ] == [
            "CTBC description-cell geometry unavailable: page=1 row=1 "
            "reason=degenerate_box"
        ]

    def test_empty_ocr_results_keep_placeholders_and_count_only_unreadable_rows(self):
        rows = [
            "115/02/09 115/02/11 28 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
            "115/02/15 115/02/23 228 6713 TW",
        ]
        page = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows))
        _set_roc_row_geometry(
            page,
            [
                ("115/02/09", "115/02/11", "28"),
                ("115/02/12", "115/02/23", "75"),
                ("115/02/15", "115/02/23", "228"),
            ],
        )

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                side_effect=["Recovered name", "", "   "],
            ),
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == [
            "Recovered name",
            "商家名稱無法辨識",
            "商家名稱無法辨識",
        ]
        _assert_unreadable_quality_finding(result, 2)

    def test_ocr_unavailable_keeps_placeholder_without_rendering(self):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        _set_roc_row_geometry(page, [("115/02/09", "115/02/11", "28")])

        with (
            patch(
                "ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=False
            ) as ocr_available,
            patch("ccas.parser.banks.ctbc_v1.extract_text_from_image") as ocr_text,
        ):
            result = _parse_mock_pages(page)

        assert result.transactions[0].merchant == "商家名稱無法辨識"
        _assert_unreadable_quality_finding(result, 1)
        page.crop.assert_not_called()
        page.search.assert_not_called()
        page.words.assert_not_called()
        page.to_image.assert_not_called()
        ocr_text.assert_not_called()
        ocr_available.assert_called_once_with()

    def test_ocr_failure_is_logged_and_does_not_block_later_rows(self, caplog):
        rows = [
            "115/02/09 115/02/11 28 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
        ]
        page = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows))
        _set_roc_row_geometry(
            page,
            [
                ("115/02/09", "115/02/11", "28"),
                ("115/02/12", "115/02/23", "75"),
            ],
        )
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                side_effect=[RuntimeError("synthetic OCR failure"), "Recovered name"],
            ),
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == [
            "商家名稱無法辨識",
            "Recovered name",
        ]
        _assert_unreadable_quality_finding(result, 1)
        failure_messages = [
            record.getMessage()
            for record in caplog.records
            if "description-cell OCR failed" in record.getMessage()
        ]
        assert failure_messages == [
            "CTBC description-cell OCR failed: page=1 row=1 error_type=RuntimeError"
        ]

    def test_page_render_failure_on_one_row_does_not_block_later_ocr(self, caplog):
        rows = [
            "115/02/09 115/02/11 28 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
        ]
        page = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows))
        _set_roc_row_geometry(
            page,
            [
                ("115/02/09", "115/02/11", "28"),
                ("115/02/12", "115/02/23", "75"),
            ],
        )
        rendered_page = page.to_image.return_value
        page.to_image.side_effect = [RuntimeError("first render failed"), rendered_page]
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                return_value="Recovered merchant",
            ),
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == [
            "商家名稱無法辨識",
            "Recovered merchant",
        ]
        failure_records = [
            record
            for record in caplog.records
            if "description-cell OCR failed" in record.getMessage()
        ]
        assert len(failure_records) == 1
        assert failure_records[0].getMessage() == (
            "CTBC description-cell OCR failed: page=1 row=1 error_type=RuntimeError"
        )
        assert failure_records[0].exc_info is not None

    def test_each_crop_uses_its_own_row_words_for_identical_dates_and_amounts(self):
        rows = [
            "115/02/09 115/02/11 28 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
        ]
        page = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows))
        _set_roc_row_geometry(
            page,
            [
                ("115/02/09", "115/02/11", "28"),
                ("115/02/12", "115/02/23", "75"),
                ("115/02/12", "115/02/23", "75"),
            ],
            x_shifts=[0.0, 10.0, 25.0],
        )

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                side_effect=["First", "Second", "Third"],
            ),
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == [
            "First",
            "Second",
            "Third",
        ]
        crop = page.to_image.return_value.original.crop
        assert [call.args[0] for call in crop.call_args_list] == [
            (80, 100, 130, 112),
            (90, 120, 150, 132),
            (105, 140, 180, 152),
        ]

    def test_crop_failure_on_first_row_keeps_placeholder_and_later_rows_recover(
        self, caplog
    ):
        rows = [
            "115/02/09 115/02/11 28 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
            "115/02/15 115/02/23 228 6713 TW",
        ]
        page = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows))
        _set_roc_row_geometry(
            page,
            [
                ("115/02/09", "115/02/11", "28"),
                ("115/02/12", "115/02/23", "75"),
                ("115/02/15", "115/02/23", "228"),
            ],
        )
        page.to_image.return_value.original.crop.side_effect = [
            ValueError("bad crop"),
            MagicMock(),
            MagicMock(),
        ]
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                side_effect=["Second", "Third"],
            ),
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == [
            "商家名稱無法辨識",
            "Second",
            "Third",
        ]
        failures = [
            record
            for record in caplog.records
            if "description-cell OCR failed" in record.getMessage()
        ]
        assert len(failures) == 1
        assert failures[0].getMessage() == (
            "CTBC description-cell OCR failed: page=1 row=1 error_type=ValueError"
        )
        assert failures[0].exc_info is not None

    def test_position_count_mismatch_skips_cell_ocr_and_logs_counts(self, caplog):
        rows = [
            "115/02/09 115/02/11 28 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
        ]
        page = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows))
        _set_roc_row_geometry(
            page,
            [
                ("115/02/09", "115/02/11", "28"),
                ("115/02/12", "115/02/23", "75"),
            ],
        )
        page.search.return_value = page.search.return_value[:1]
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch("ccas.parser.banks.ctbc_v1.extract_text_from_image") as ocr_text,
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == [
            "商家名稱無法辨識",
            "商家名稱無法辨識",
        ]
        _assert_unreadable_quality_finding(result, 2)
        ocr_text.assert_not_called()
        page.words.assert_not_called()
        page.to_image.assert_not_called()
        assert [
            record.getMessage()
            for record in caplog.records
            if "position count mismatch" in record.getMessage()
        ] == [
            "CTBC description-cell OCR skipped, position count mismatch: "
            "page=1, matches=2, positions=1"
        ]

    def test_header_like_cell_ocr_text_does_not_drop_the_row(self):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        _set_roc_row_geometry(page, [("115/02/09", "115/02/11", "28")])

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                return_value="帳單分期",
            ),
        ):
            result = _parse_mock_pages(page)

        assert len(result.transactions) == 1
        assert result.transactions[0].amount == 28

    def test_missing_row_position_logs_no_position_reason(self, caplog):
        from ccas.parser.banks.ctbc_v1 import (
            _RE_TRANSACTION_LINE_ROC,
            _description_cell_bbox,
        )

        match = _RE_TRANSACTION_LINE_ROC.search("115/02/09 115/02/11 28 6713 TW")
        assert match is not None
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        assert (
            _description_cell_bbox([], match, None, page_number=4, row_index=7) is None
        )
        assert [record.getMessage() for record in caplog.records] == [
            "CTBC description-cell geometry unavailable: page=4 row=7 "
            "reason=no_position"
        ]

    def test_inline_description_does_not_trigger_cell_ocr(self):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 A 28 6713 TW"
        )

        with patch("ccas.parser.banks.ctbc_v1.extract_text_from_image") as ocr_text:
            result = _parse_mock_pages(page)

        assert result.transactions[0].merchant == "A"
        ocr_text.assert_not_called()
        page.crop.assert_not_called()
        page.to_image.assert_not_called()
        page.words.assert_not_called()

    def test_matched_merchant_image_does_not_trigger_cell_ocr(self):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        page.images = [
            {
                "x0": 125.0,
                "x1": 155.0,
                "width": 40.0,
                "top": 100.0,
                "bottom": 110.0,
            }
        ]
        page.search.return_value = [{"top": 100.0, "bottom": 112.0}]

        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                return_value="Image merchant",
            ) as ocr_text,
        ):
            result = _parse_mock_pages(page)

        assert result.transactions[0].merchant == "Image merchant"
        assert result.needs_review is False
        assert ocr_text.call_count == 1
        page.crop.assert_called_once_with((125.0, 100.0, 155.0, 110.0))
        page.words.assert_not_called()

    def test_merchant_image_failure_keeps_legacy_warning_and_traceback(self, caplog):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        page.images = [
            {
                "x0": 125.0,
                "x1": 155.0,
                "width": 40.0,
                "top": 100.0,
                "bottom": 110.0,
            }
        ]
        page.search.return_value = [{"top": 100.0, "bottom": 112.0}]
        page.crop.side_effect = ValueError("sensitive image failure")
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True):
            result = _parse_mock_pages(page)

        assert result.transactions[0].merchant == "商家名稱無法辨識"
        failure_records = [
            record
            for record in caplog.records
            if "商戶圖片 OCR 失敗" in record.getMessage()
        ]
        assert len(failure_records) == 1
        assert failure_records[0].getMessage() == "商戶圖片 OCR 失敗: x=125 y=100"
        assert failure_records[0].exc_info is not None

    def test_ocr_merchant_stays_readable_beside_empty_merchant_row(self):
        page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT
            + "\n115/02/09 115/02/11 28 6713 TW"
            + "\n115/02/12 115/02/23 75 6713 TW"
        )
        page.images = [{"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0}]
        page.search.return_value = [
            {"top": 100.0, "bottom": 110.0},
            {"top": 120.0, "bottom": 130.0},
        ]

        with patch(
            "ccas.parser.banks.ctbc_v1._ocr_merchant_image",
            return_value="OCR MARKET",
        ):
            result = _parse_mock_pages(page)

        assert [item.merchant for item in result.transactions] == [
            "OCR MARKET",
            "商家名稱無法辨識",
        ]
        _assert_unreadable_quality_finding(result, 1)


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [CTBC_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_basic_transactions(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(CTBC_TRANSACTION_ROWS)

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 3
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 350
        assert txns[0].trans_date == date(2026, 3, 1)
        assert txns[0].posting_date == date(2026, 3, 3)
        assert txns[0].card_last4 == "1234"

    def test_extracts_transaction_with_comma_amount(self):
        parser = _make_parser()
        pages = self._make_pages_with_table([CTBC_INSTALLMENT_ROW])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 1
        assert txns[0].amount == 1250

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
        table1 = [CTBC_TABLE_HEADER_ROW, CTBC_TRANSACTION_ROWS[0]]
        table2 = [CTBC_TABLE_HEADER_ROW, CTBC_TRANSACTION_ROWS[1]]
        page1 = make_mock_page("", tables=[table1])
        page2 = make_mock_page("", tables=[table2])

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page1, page2]), 2026, 3
        )

        assert len(txns) == 2


# -- can_parse tests --


class TestCanParse:
    def test_can_parse_returns_true_for_ctbc(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(CTBC_FIRST_PAGE_TEXT)
        assert parser.can_parse(make_statement_pages(mock_page)) is True

    def test_can_parse_returns_false_for_non_ctbc(self, tmp_path):
        parser = _make_parser()

        mock_page = make_mock_page(CTBC_NON_CTBC_PAGE_TEXT)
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

        table = [CTBC_TABLE_HEADER_ROW, *CTBC_TRANSACTION_ROWS]
        mock_page = make_mock_page(CTBC_FIRST_PAGE_TEXT, tables=[table])

        result = parser.parse(make_statement_pages(mock_page))

        assert result.bank_code == "CTBC"
        assert result.billing_month == EXPECTED_BILLING_MONTH
        assert result.total_amount == EXPECTED_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_DUE_DATE
        assert len(result.transactions) == 3
        # Labeled format has an exact 繳費截止日 → precise, not estimated.
        assert result.due_date_estimated is False


# -- ROC format tests (real CTBC PDFs) --


class TestIdentifyRoc:
    def test_identifies_by_url_and_roc_header(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT))
            )
            is True
        )

    def test_rejects_url_only_without_roc_header(self):
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page("some text https://ctbc.tw/link"))
            )
            is False
        )

    def test_accepts_roc_header_without_url(self):
        """Older CTBC PDFs (ROC 106-110) have ROC header but no ctbc.tw URL."""
        parser = _make_parser()
        assert (
            parser.can_parse(
                make_statement_pages(make_mock_page("115 03 1 / 3\nsome text"))
            )
            is True
        )


class TestExtractSummaryRoc:
    def test_extracts_roc_billing_month(self):
        parser = _make_parser()
        page1 = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT)
        page3 = make_mock_page(CTBC_ROC_PAYMENT_PAGE_TEXT)

        result = parse_fixture_result(parser, [page1, page3])

        assert result.billing_month == EXPECTED_ROC_BILLING_MONTH

    def test_extracts_roc_total_amount_from_payment_page(self):
        parser = _make_parser()
        page1 = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT)
        page3 = make_mock_page(CTBC_ROC_PAYMENT_PAGE_TEXT)

        result = parse_fixture_result(parser, [page1, page3])

        assert result.total_amount == EXPECTED_ROC_TOTAL_AMOUNT

    def test_extracts_roc_due_date_from_payment_page(self):
        parser = _make_parser()
        page1 = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT)
        page3 = make_mock_page(CTBC_ROC_PAYMENT_PAGE_TEXT)

        result = parse_fixture_result(parser, [page1, page3])

        assert result.due_date == EXPECTED_ROC_DUE_DATE
        assert result.due_date_estimated is False


class TestExtractTransactionsRoc:
    def test_extracts_roc_transactions(self):
        parser = _make_parser()
        page = make_mock_page(CTBC_ROC_TXN_PAGE_TEXT)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 4
        assert txns[0].trans_date == date(2026, 2, 9)
        assert txns[0].posting_date == date(2026, 2, 11)
        assert txns[0].amount == 28
        assert txns[0].card_last4 == "6713"
        assert txns[0].merchant == "商家名稱無法辨識"

    def test_extracts_roc_transaction_with_single_character_inline_merchant(self):
        parser = _make_parser()
        page = make_mock_page("114/09/03 114/09/05 A 123 5678 TW\n")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2025, 3
        )

        assert len(txns) == 1
        assert txns[0].trans_date == date(2025, 9, 3)
        assert txns[0].posting_date == date(2025, 9, 5)
        assert txns[0].merchant == "A"
        assert txns[0].amount == 123
        assert txns[0].card_last4 == "5678"

    def test_inline_roc_merchant_takes_precedence_over_image(self):
        parser = _make_parser()
        page = make_mock_page("114/09/03 114/09/05 INLINE MARKET 123 5678 TW\n")
        page.images = [{"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0}]
        page.search.return_value = [{"top": 100.0, "bottom": 110.0}]

        with patch(
            "ccas.parser.banks.ctbc_v1._ocr_merchant_image",
            return_value="OCR MERCHANT",
        ):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 3
            )

        assert len(txns) == 1
        assert txns[0].merchant == "INLINE MARKET"
        assert txns[0].amount == 123

    def test_inline_row_without_image_does_not_shift_other_merchants(self):
        parser = _make_parser()
        text = (
            "114/09/01 114/09/02 10 1234 TW\n"
            "114/09/03 114/09/04 INLINE COFFEE SHOP 20 1234 TW\n"
            "114/09/05 114/09/06 30 1234 TW\n"
        )
        page = make_mock_page(text)
        page.images = [
            {"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0},
            {"x0": 125.0, "width": 40.0, "top": 140.0, "bottom": 150.0},
        ]
        page.search.return_value = [
            {"top": 100.0, "bottom": 110.0},
            {"top": 120.0, "bottom": 130.0},
            {"top": 140.0, "bottom": 150.0},
        ]

        with patch(
            "ccas.parser.banks.ctbc_v1._ocr_merchant_image",
            side_effect=lambda _page, img: {
                100.0: "FIRST IMAGE MERCHANT",
                140.0: "LAST IMAGE MERCHANT",
            }[float(img["top"])],
        ):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 3
            )

        assert [txn.merchant for txn in txns] == [
            "FIRST IMAGE MERCHANT",
            "INLINE COFFEE SHOP",
            "LAST IMAGE MERCHANT",
        ]
        assert [txn.amount for txn in txns] == [10, 20, 30]

    def test_warns_for_unmatched_row_and_unused_merchant_image(self, caplog):
        parser = _make_parser()
        text = (
            "114/09/01 114/09/02 INLINE MARKET 10 1234 TW\n"
            "114/09/03 114/09/04 20 1234 TW\n"
        )
        page = make_mock_page(text)
        page.images = [{"x0": 125.0, "width": 40.0, "top": 180.0, "bottom": 190.0}]
        page.search.return_value = [
            {"top": 100.0, "bottom": 110.0},
            {"top": 120.0, "bottom": 130.0},
        ]
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        # Pin OCR availability: the geometry warning is only emitted when the
        # description-cell OCR path runs, and CI has no tesseract binary.
        with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 3
            )

        assert [txn.merchant for txn in txns] == [
            "INLINE MARKET",
            "商家名稱無法辨識",
        ]
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.name == "ccas.parser.banks.ctbc_v1"
            and record.levelname == "WARNING"
            and "找不到摘要列" not in record.getMessage()
        ]
        assert warnings == [
            "CTBC description-cell geometry unavailable: page=1 row=2 "
            "reason=no_row_words",
            "CTBC ROC merchant image matching incomplete: page=1, "
            "unmatched_rows=1, unused_images=1",
            "CTBC transactions have unreadable merchants: unreadable_count=1 "
            "total_transaction_count=2",
        ]

    def test_warns_when_transaction_matches_and_search_positions_mismatch(self, caplog):
        parser = _make_parser()
        text = "114/09/01 114/09/02 10 1234 TW\n114/09/03 114/09/04 20 1234 TW\n"
        page = make_mock_page(text)
        page.images = [{"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0}]
        page.search.return_value = [{"top": 100.0, "bottom": 110.0}]
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with patch("ccas.parser.banks.ctbc_v1._ocr_merchant_image", return_value=""):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 3
            )

        assert [txn.merchant for txn in txns] == [
            "商家名稱無法辨識",
            "商家名稱無法辨識",
        ]
        messages = [record.getMessage() for record in caplog.records]
        assert (
            "CTBC ROC search position count mismatch: page=1, matches=2, positions=1"
        ) in messages

    def test_all_matched_rows_and_images_log_no_warning(self, caplog):
        parser = _make_parser()
        text = "114/09/01 114/09/02 10 1234 TW\n114/09/03 114/09/04 20 1234 TW\n"
        page = make_mock_page(text)
        page.images = [
            {"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0},
            {"x0": 125.0, "width": 40.0, "top": 120.0, "bottom": 130.0},
        ]
        page.search.return_value = [
            {"top": 100.0, "bottom": 110.0},
            {"top": 120.0, "bottom": 130.0},
        ]
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with patch(
            "ccas.parser.banks.ctbc_v1._ocr_merchant_image",
            side_effect=["FIRST MERCHANT", "SECOND MERCHANT"],
        ):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 3
            )

        assert [txn.merchant for txn in txns] == ["FIRST MERCHANT", "SECOND MERCHANT"]
        warning_messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "ccas.parser.banks.ctbc_v1"
            and record.levelname == "WARNING"
            and "找不到摘要列" not in record.getMessage()
        ]
        assert warning_messages == []

    def test_no_image_fallback_does_not_warn(self, caplog):
        parser = _make_parser()
        page = make_mock_page("114/09/01 114/09/02 10 1234 TW\n")
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=False):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2025, 3
            )

        assert len(txns) == 1
        assert txns[0].merchant == "商家名稱無法辨識"
        warning_messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "ccas.parser.banks.ctbc_v1"
            and record.levelname == "WARNING"
            and "找不到摘要列" not in record.getMessage()
        ]
        assert warning_messages == [
            "CTBC transactions have unreadable merchants: unreadable_count=1 "
            "total_transaction_count=1"
        ]

    def test_skips_non_transaction_lines(self):
        """Summary and payment lines should not match transaction regex."""
        parser = _make_parser()
        text = "115/03/10 3,292 2,967 0 3,292 0 +2,967\n115/03/02 -3,292\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 0

    def test_malformed_roc_transaction_skipped(self, caplog):
        """ROC transaction with invalid date should be skipped."""
        parser = _make_parser()
        text = "999/99/99 999/99/99 100 1234 TW\n"
        page = make_mock_page(text)

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 0

    def test_filters_non_transaction_merchant(self):
        """Transactions with known header merchant names are filtered out."""
        parser = _make_parser()
        text = "115/02/09 115/02/11 28 6713 TW\n115/02/12 115/02/23 75 6713 TW\n"
        page = make_mock_page(text)

        merchants = iter(["消費暨收費摘要表", "全聯福利中心"])
        with patch(
            "ccas.parser.banks.ctbc_v1._match_merchant_to_transaction",
            side_effect=lambda *_a, **_kw: next(merchants),
        ):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2026, 3
            )

        assert len(txns) == 1
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 75

    def test_filter_does_not_shift_subsequent_merchants(self):
        """After a filtered merchant, subsequent real merchants stay aligned."""
        parser = _make_parser()
        text = (
            "115/02/09 115/02/11 28 6713 TW\n"
            "115/02/12 115/02/23 75 6713 TW\n"
            "115/02/14 115/02/25 150 6713 TW\n"
        )
        page = make_mock_page(text)

        merchants = iter(["消費暨收費摘要表", "全聯福利中心", "統一超商"])
        with patch(
            "ccas.parser.banks.ctbc_v1._match_merchant_to_transaction",
            side_effect=lambda *_a, **_kw: next(merchants),
        ):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2026, 3
            )

        assert len(txns) == 2
        assert txns[0].merchant == "全聯福利中心"
        assert txns[1].merchant == "統一超商"


class TestExtractTransactionsRocIssue211:
    """Issue #211: ROC rows with signed amounts or optional card/country columns."""

    @pytest.mark.parametrize(
        ("line", "expected_amount", "expected_merchant", "expected_card_last4"),
        [
            ("115/01/15 115/01/19 109 6713 TW", 109, None, "6713"),
            ("115/01/17 115/01/19 -109 6713 TW", -109, None, "6713"),
            (
                "110/07/05 110/07/07 APPLE.COM/BILL -170 0813 IE TWD -170.00",
                -170,
                "APPLE.COM/BILL",
                "0813",
            ),
            ("110/07/08 110/07/09 -153", -153, None, None),
            ("113/04/10 113/04/10 1,800 3283", 1800, None, "3283"),
            ("106/11/28 107/02/09 11,604", 11604, None, None),
            ("107/01/12 107/01/17 A 59 6149 TW", 59, "A", "6149"),
            (
                "118/12/05 118/12/06 SHOP -1,234 9999 NL TWD -1,234.56",
                -1234,
                "SHOP",
                "9999",
            ),
        ],
    )
    def test_parses_roc_transaction_shapes(
        self,
        line: str,
        expected_amount: int,
        expected_merchant: str | None,
        expected_card_last4: str | None,
    ):
        parser = _make_parser()
        page = make_mock_page(f"{line}\n")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].amount == expected_amount
        assert txns[0].currency == "TWD"
        assert txns[0].card_last4 == expected_card_last4
        if expected_merchant is not None:
            assert expected_merchant in txns[0].merchant

    @pytest.mark.parametrize(
        "line",
        [
            "115/01/28 -177",
            "115/02/10 177 3,401 0 177 109 +3,292",
            "115/02/28 90156xx4758x 3,292",
        ],
    )
    def test_ignores_single_date_and_summary_rows(self, line: str):
        parser = _make_parser()
        page = make_mock_page(f"{line}\n")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert txns == ()

    def test_reconciles_statement_rows_with_summary_lines_in_order(self):
        parser = _make_parser()
        page = make_mock_page(
            "\n".join(
                [
                    "115/02/10 177 3,401 0 177 109 +3,292",
                    "115/01/28 -177",
                    "115/01/15 115/01/19 54 6713 TW",
                    "115/01/16 115/01/19 195 6713 TW",
                    "115/01/17 115/01/19 -109 6713 TW",
                    "113/04/10 113/04/10 1,800 3283",
                    "115/02/28 90156xx4758x 3,292",
                ]
            )
        )

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert [txn.amount for txn in txns] == [54, 195, -109, 1800]

    @pytest.mark.parametrize(
        ("line", "expected_amount"),
        [
            ("115/01/15 115/01/19 SHOP 100 6713 TW TWD", 100),
            ("115/01/15 115/01/19 SHOP 100 6713 TW 備註", 100),
            ("115/01/15 115/01/19 SHOP 100 6713 TW", 100),
            ("118/12/05 118/12/06 SHOP -1,234 9999 NL TWD -1,234.56", -1234),
        ],
    )
    def test_parses_roc_rows_with_tolerant_tail(self, line: str, expected_amount: int):
        parser = _make_parser()
        page = make_mock_page(f"{line}\n")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].amount == expected_amount
        assert "SHOP" in txns[0].merchant

    def test_new_roc_regex_matches_every_line_matched_by_old_regex(self):
        old_regex = re.compile(
            r"(?P<trans_date>\d{3}/\d{2}/\d{2})\s+"
            r"(?P<posting_date>\d{3}/\d{2}/\d{2})\s+"
            r"(?:(?P<description>.*?)\s+)?"
            r"(?P<amount>[\d,]+)\s+(?P<card_last4>\d{4})\s+"
            r"(?P<currency>[A-Z]{2,4})"
        )
        candidate_lines = [
            *CTBC_ROC_TXN_PAGE_TEXT.splitlines(),
            *_BARE_TRANSACTION_PAGE.splitlines(),
            *_CTBC_UNREADABLE_MERCHANT_ROWS.splitlines(),
            "116/02/04 116/02/06 A 91 0000 TW",
            "116/02/04 116/02/06 52 0000 TW",
            "114/09/03 114/09/05 A 123 5678 TW",
            "114/09/03 114/09/05 INLINE MARKET 123 5678 TW",
            "114/09/03 114/09/04 INLINE COFFEE SHOP 20 1234 TW",
            "115/02/09 115/02/11 28 6713 TW",
            "115/01/15 115/01/19 109 6713 TW",
            "107/01/12 107/01/17 A 59 6149 TW",
            "115/01/15 115/01/19 SHOP 100 6713 TW TWD",
            "115/01/15 115/01/19 SHOP 100 6713 TW 備註",
            "115/01/15 115/01/19 SHOP 100 6713 TW",
        ]

        for line in candidate_lines:
            if old_regex.search(line) is not None:
                assert _RE_TRANSACTION_LINE_ROC.search(line) is not None, line

    def test_warns_on_unmatched_two_date_roc_line_without_pii(self, caplog):
        parser = _make_parser()
        page = make_mock_page("header\n115/01/15 115/01/19 SECRET MERCHANT NO_AMOUNT\n")

        with caplog.at_level("WARNING"):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2026, 3
            )

        assert txns == ()
        warnings = [
            rec.getMessage()
            for rec in caplog.records
            if rec.levelname == "WARNING" and "找不到摘要列" not in rec.getMessage()
        ]
        assert len(warnings) == 1
        assert "1" in warnings[0]
        assert "2" in warnings[0]
        assert "SECRET" not in warnings[0]
        assert "MERCHANT" not in warnings[0]
        assert "NO_AMOUNT" not in warnings[0]

    def test_previous_payment_single_date_row_does_not_become_transaction(self):
        parser = _make_parser()
        page = make_mock_page("115/01/28 -177\n110/07/08 110/07/09 -153\n")

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2026, 3
        )

        assert len(txns) == 1
        assert txns[0].amount == -153

    def test_consecutive_amount_only_rows_with_same_dates_are_all_kept(self):
        parser = _make_parser()
        page = make_mock_page(
            "\n".join(
                [
                    "107/05/28 107/06/08 150",
                    "107/05/28 107/06/08 6,226",
                    "107/05/09 107/05/11 128 6149 TW",
                ]
            )
        )

        txns = parse_fixture_transactions(
            parser, cast(list[StatementPage], [page]), 2018, 3
        )

        assert [txn.amount for txn in txns] == [150, 6226, 128]

    def test_roc_installment_principal_ocr_merchant_is_not_dropped(self):
        parser = _make_parser()
        page = make_mock_page(
            "\n".join(
                [
                    "107/05/28 107/06/08 150",
                    "107/05/28 107/06/08 6,226",
                ]
            )
        )

        with patch(
            "ccas.parser.banks.ctbc_v1._match_merchant_to_transaction",
            side_effect=["帳分利息", "帳單分期"],
        ):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2018, 3
            )

        assert [txn.amount for txn in txns] == [150, 6226]
        assert txns[1].merchant == "帳單分期"


# -- New tests for OCR normalization, zero-balance bills, and garbled PDFs --


class TestNormalizeOcrMerchant:
    """Tests for the unified normalize_ocr_merchant SSOT (ocr_postprocess).

    The former CTBC regex rules (``_OCR_MERCHANT_NORMALIZATION_RULES``) were
    merged into ``ocr_postprocess.normalize_ocr_merchant`` and now run before
    the brand-string corrections. These cases prove the merged function still
    applies the former regex corrections.
    """

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("Pi一金家便利商店", "全家便利商店"),
            ("Pi一全家便利商店", "全家便利商店"),
            ("Pi一了Y一ELEVEN", "7-ELEVEN"),
            ("Pi一了Y了一ELEVEN", "7-ELEVEN"),
            ("PIiI一了Y一ELEVEN", "7-ELEVEN"),
            ("連加未麥芝勞", "麥當勞"),
            ("台灣麥當馮餐廳一489", "麥當勞餐廳一489"),
            ("無印恨品", "無印良品"),
            ("全聯福利中心", "全聯福利中心"),  # no-op for clean input
            ("", ""),
        ],
    )
    def test_normalizes_known_ocr_errors(self, raw: str, expected: str):
        from ccas.parser.banks.ctbc.ocr_postprocess import normalize_ocr_merchant

        assert normalize_ocr_merchant(raw) == expected


class TestExtractSummaryZeroBalanceFallback:
    """Integration test: 2-page zero-balance bill uses page1 fallbacks."""

    def test_two_page_zero_balance_parses_correctly(self):
        parser = _make_parser()
        page1 = make_mock_page(CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT)
        page2 = make_mock_page(CTBC_ROC_ZERO_BALANCE_TXN_PAGE_TEXT)

        result = parse_fixture_result(parser, [page1, page2])

        assert result.billing_month == "2024-01"
        assert result.total_amount == 0
        assert result.due_date.day == 28
        assert result.due_date.month == 1
        assert result.due_date.year == 2024
        # Day-28 fallback path → due date is estimated.
        assert result.due_date_estimated is True

    def test_two_page_zero_balance_sets_estimated_flag_on_parse_result(self):
        """End-to-end parse() threads due_date_estimated=True into ParseResult."""
        parser = _make_parser()
        page1 = make_mock_page(CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT)
        page2 = make_mock_page(CTBC_ROC_ZERO_BALANCE_TXN_PAGE_TEXT)

        result = parser.parse(make_statement_pages(page1, page2))

        assert result.due_date == date(2024, 1, 28)
        assert result.due_date_estimated is True


# internal seam


class TestDueDateRocWindow:
    """_extract_due_date_roc 候選範圍驗證（取代脆弱的 matches[-1]）。"""

    def test_single_date_still_resolves(self):
        from ccas.parser.banks.ctbc_v1 import _extract_due_date_roc

        text = "$1,000 115/03/28\n"
        assert _extract_due_date_roc(text, "2026-03") == date(2026, 3, 28)

    def test_trailing_out_of_window_noise_is_ignored(self):
        """A noise ROC date after the cutoff must not be taken as the due date."""
        from ccas.parser.banks.ctbc_v1 import _extract_due_date_roc

        # Cutoff 115/03/28 then a stray date two months later (outside window).
        text = "$1,000 115/03/28\n備註 115/05/20\n"
        assert _extract_due_date_roc(text, "2026-03") == date(2026, 3, 28)

    def test_returns_none_when_no_candidate_in_window(self):
        """All candidates out of window → None, so caller falls back to page 1."""
        from ccas.parser.banks.ctbc_v1 import _extract_due_date_roc

        text = "115/01/05\n"
        assert _extract_due_date_roc(text, "2026-03") is None


class TestRefundNegation:
    """CTBC 退款 / 貸方明細應保留為負數（與 refund_policy 一致）。

    兩條交易路徑（labeled 表格、ROC 文字行）此前完全不做負數化，退款被
    記為正數消費，造成對帳金額膨脹。
    """

    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [CTBC_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_labeled_refund_merchant_negated(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(
            [["03/01", "03/03", "1234", "退款-某商店", "500"]]
        )
        txns = parse_fixture_transactions(parser, pages, 2026, 3)
        assert len(txns) == 1
        assert txns[0].amount == -500

    def test_labeled_accounting_parentheses_negated(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(
            [["03/01", "03/03", "1234", "一般消費", "(500)"]]
        )
        txns = parse_fixture_transactions(parser, pages, 2026, 3)
        assert len(txns) == 1
        assert txns[0].amount == -500

    def test_labeled_empty_merchant_keeps_refund_sign_and_placeholder(self):
        parser = _make_parser()
        pages = self._make_pages_with_table([["03/01", "03/03", "1234", "", "(500)"]])

        txns = parse_fixture_transactions(parser, pages, 2026, 3)

        assert len(txns) == 1
        assert txns[0].merchant == "商家名稱無法辨識"
        assert txns[0].amount == -500
        assert is_refund_merchant(txns[0].merchant) is False
        assert _is_non_transaction_merchant(txns[0].merchant) is False

    def test_labeled_normal_purchase_stays_positive(self):
        parser = _make_parser()
        pages = self._make_pages_with_table(
            [["03/01", "03/03", "1234", "全聯福利中心", "350"]]
        )
        txns = parse_fixture_transactions(parser, pages, 2026, 3)
        assert txns[0].amount == 350

    def test_roc_refund_merchant_negated(self):
        parser = _make_parser()
        page = make_mock_page("115/02/09 115/02/11 28 6713 TW\n")
        with patch(
            "ccas.parser.banks.ctbc_v1._match_merchant_to_transaction",
            return_value="退款-某商店",
        ):
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [page]), 2026, 3
            )
        assert len(txns) == 1
        assert txns[0].amount == -28


class TestIsNonTransactionMerchant:
    """Tests for the _is_non_transaction_merchant helper."""

    @pytest.mark.parametrize(
        "merchant",
        ["消費暨收費摘要表", "帳單分期入帳", "帳單分期"],
    )
    def test_rejects_known_headers(self, merchant: str):
        assert _is_non_transaction_merchant(merchant) is True

    @pytest.mark.parametrize(
        "merchant",
        ["全聯福利中心", "統一超商", "本行扣繳", ""],
    )
    def test_accepts_real_merchants(self, merchant: str):
        assert _is_non_transaction_merchant(merchant) is False


class TestIsGarbled:
    """Tests for the _is_garbled helper."""

    def test_detects_garbled_text(self):
        from ccas.parser.banks.ctbc_v1 import _is_garbled

        assert _is_garbled(CTBC_GARBLED_TEXT) is True

    def test_clean_text_not_garbled(self):
        from ccas.parser.banks.ctbc_v1 import _is_garbled

        assert _is_garbled(CTBC_ROC_FIRST_PAGE_TEXT) is False

    def test_empty_text_not_garbled(self):
        from ccas.parser.banks.ctbc_v1 import _is_garbled

        assert _is_garbled("") is False

    def test_few_cid_tokens_not_garbled(self):
        from ccas.parser.banks.ctbc_v1 import _is_garbled

        assert _is_garbled("(cid:1)(cid:2)(cid:3)") is False


class TestExtractTotalAmountPage1:
    """Tests for _extract_total_amount_page1."""

    def test_extracts_zero_amount(self):
        from ccas.parser.banks.ctbc_v1 import _extract_total_amount_page1

        assert _extract_total_amount_page1(CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT) == 0

    def test_extracts_nonzero_amount(self):
        from ccas.parser.banks.ctbc_v1 import _extract_total_amount_page1

        text = (
            "115 03 1 / 3\n402\n115/04 7.7\ni APP\n80,000\n"
            "/ 80,000/ 80,000\n( ) 2,967 7.7%\n115/04\n1,000 ( )\n"
        )
        assert _extract_total_amount_page1(text) == 2967

    def test_returns_none_when_no_rate_line(self):
        from ccas.parser.banks.ctbc_v1 import _extract_total_amount_page1

        assert _extract_total_amount_page1("no useful content here") is None

    def test_does_not_misidentify_credit_limit(self):
        from ccas.parser.banks.ctbc_v1 import _extract_total_amount_page1

        # "80,000" appears on page 1 but without a rate% suffix — must not match it
        result = _extract_total_amount_page1(CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT)
        assert result != 80000


class TestExtractDueDatePage1:
    """Tests for _extract_due_date_page1 (returns (date, estimated))."""

    def test_extracts_year_month_defaults_to_day28_and_flags_estimated(self):
        from ccas.parser.banks.ctbc_v1 import _extract_due_date_page1

        # 2-page zero-balance bill: page 1 has only ROC year+month (no day),
        # so the cutoff is estimated as day 28 and flagged estimated=True.
        result = _extract_due_date_page1(CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT)
        assert result == (date(2024, 1, 28), True)

    def test_returns_none_when_no_roc_year_month(self):
        from ccas.parser.banks.ctbc_v1 import _extract_due_date_page1

        assert _extract_due_date_page1("no dates here") is None

    def test_prefers_full_roc_date_and_is_not_estimated(self):
        from ccas.parser.banks.ctbc_v1 import _extract_due_date_page1

        # When a complete NNN/MM/DD date is present on page 1, it is the exact
        # cutoff and must NOT be flagged as estimated.
        text_with_full_date = "113/01 7.58\n繳款截止日 113/01/20\n"
        result = _extract_due_date_page1(text_with_full_date)
        assert result == (date(2024, 1, 20), False)


class TestCanParseOcrFallback:
    """Tests for can_parse() OCR fallback on garbled PDFs."""

    def test_can_parse_uses_ocr_when_text_fails(self):
        """can_parse returns True when pdfplumber text fails but OCR identifies CTBC."""
        from unittest.mock import patch as _patch

        from ccas.parser.banks.ctbc_v1 import CtbcV1Parser

        parser = CtbcV1Parser()
        mock_page = make_mock_page(CTBC_GARBLED_TEXT)

        with (
            _patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            _patch(
                "ccas.parser.banks.ctbc_v1._ocr_page_full",
                return_value=CTBC_ROC_FIRST_PAGE_TEXT,
            ),
        ):
            assert parser.can_parse(make_statement_pages(mock_page)) is True

    def test_can_parse_returns_false_when_both_text_and_ocr_fail(self):
        """can_parse returns False when both pdfplumber and OCR yield
        unrecognized text."""
        from unittest.mock import patch as _patch

        from ccas.parser.banks.ctbc_v1 import CtbcV1Parser

        parser = CtbcV1Parser()
        mock_page = make_mock_page(CTBC_GARBLED_TEXT)

        with (
            _patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            _patch("ccas.parser.banks.ctbc_v1._ocr_page_full", return_value=""),
        ):
            assert parser.can_parse(make_statement_pages(mock_page)) is False


def test_garbled_statement_reads_payment_and_closing_date_before_ocr() -> None:
    raw = f"{CTBC_GARBLED_TEXT}\n帳單結帳日：2026/03/20\n( ) 12,345 7.7%\n800\n"
    ocr = (
        CTBC_FIRST_PAGE_TEXT
        + "\n115/03/25 0 12345 0 0 0 +12345\n( ) 12,345 7.7%\n900\n"
    )
    parser = _make_parser()
    with patch("ccas.parser.banks.ctbc_v1._ocr_page_full", return_value=ocr):
        result = parser.parse(make_statement_pages(make_mock_page(raw)))
    assert result.billing_month == EXPECTED_BILLING_MONTH
    assert result.due_date == EXPECTED_DUE_DATE
    assert result.total_amount == EXPECTED_TOTAL_AMOUNT
    assert result.min_payment == 800
    assert result.closing_date == date(2026, 3, 20)
    assert result.statement_balance is not None
    assert result.statement_balance.new_charges == EXPECTED_TOTAL_AMOUNT
