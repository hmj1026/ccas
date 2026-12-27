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
    ParseResult,
    QualityFinding,
    assess_parse_result,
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


# -- _identify & can_parse tests --


class TestIdentifyAndCanParse:
    def test_can_parse_identifies_ctbc_variants_and_rejects_non_matching(self):
        parser = _make_parser()
        cases = [
            ("labeled-ctbc", CTBC_FIRST_PAGE_TEXT, True),
            ("non-ctbc", CTBC_NON_CTBC_PAGE_TEXT, False),
            ("empty", "", False),
            ("partial-match", "中國信託 一般服務", False),
            ("roc-url-and-header", CTBC_ROC_FIRST_PAGE_TEXT, True),
            ("url-without-roc-header", "some text https://ctbc.tw/link", False),
            ("roc-header-without-url", "115 03 1 / 3\nsome text", True),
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

    def test_can_parse_ocr_fallback_on_garbled_text(self):
        parser = CtbcV1Parser()
        for label, ocr_text, expected in [
            ("ocr-identifies-ctbc", CTBC_ROC_FIRST_PAGE_TEXT, True),
            ("ocr-unrecognized", "", False),
        ]:
            mock_page = make_mock_page(CTBC_GARBLED_TEXT)
            with (
                patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
                patch(
                    "ccas.parser.banks.ctbc_v1._ocr_page_full",
                    return_value=ocr_text,
                ),
            ):
                actual = parser.can_parse(make_statement_pages(mock_page))
                assert actual is expected, (
                    f"case {label!r}: expected {expected}, got {actual}"
                )


# -- _extract_summary tests --


class TestExtractSummary:
    def test_extracts_labeled_summary(self):
        parser = _make_parser()
        page = make_mock_page(CTBC_FIRST_PAGE_TEXT)

        result = parse_fixture_result(parser, [page])

        assert result.billing_month == EXPECTED_BILLING_MONTH
        assert result.total_amount == EXPECTED_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_DUE_DATE
        # Labeled format carries an exact 繳費截止日 — not estimated.
        assert result.due_date_estimated is False

    def test_raises_on_missing_summary_fields(self):
        parser = _make_parser()
        cases = [
            ("missing-due-date", CTBC_SUMMARY_MISSING_DUE_DATE_TEXT, "繳費截止日"),
            ("missing-total", CTBC_SUMMARY_MISSING_TOTAL_TEXT, "應繳總額"),
        ]
        for label, text, pattern in cases:
            with pytest.raises(ParseError, match=pattern):
                parse_fixture_result(parser, [make_mock_page(text)])

    def test_extracts_roc_summary_from_payment_page(self):
        parser = _make_parser()
        page1 = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT)
        page3 = make_mock_page(CTBC_ROC_PAYMENT_PAGE_TEXT)

        result = parse_fixture_result(parser, [page1, page3])

        assert result.billing_month == EXPECTED_ROC_BILLING_MONTH
        assert result.total_amount == EXPECTED_ROC_TOTAL_AMOUNT
        assert result.due_date == EXPECTED_ROC_DUE_DATE
        assert result.due_date_estimated is False

    def test_two_page_zero_balance_fallback_sets_estimated_due_date(self):
        parser = _make_parser()
        page1 = make_mock_page(CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT)
        page2 = make_mock_page(CTBC_ROC_ZERO_BALANCE_TXN_PAGE_TEXT)

        summary = parse_fixture_result(parser, [page1, page2])
        assert summary.billing_month == "2024-01"
        assert summary.total_amount == 0
        assert summary.due_date == date(2024, 1, 28)
        assert summary.due_date_estimated is True

        full = parser.parse(make_statement_pages(page1, page2))
        assert full.due_date == date(2024, 1, 28)
        assert full.due_date_estimated is True


class TestBareSummaryMetadata:
    def test_bare_closing_date_precedence_and_matching(self):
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

        # Labelled closing date keeps precedence.
        labelled_page1 = _bare_summary_page1().replace(
            "本期應繳總額：NT$ 4,870",
            "本期應繳總額：NT$ 4,870\n帳單結帳日：2027/03/25",
        )
        labelled = _parse_text_pages(
            labelled_page1, _BARE_TRANSACTION_PAGE, "$4,870( ) $1,200( )"
        )
        assert labelled.closing_date == date(2027, 3, 25)

        # Bare closing date requires matching total.
        mismatched_row = _BARE_SUMMARY_ROW.removesuffix("+4,870") + "+4,871"
        mismatched = _parse_text_pages(
            _bare_summary_page1(), mismatched_row, "$4,870( ) $1,200( )"
        )
        assert mismatched.closing_date is None
        assert mismatched.total_amount == 4870
        assert mismatched.needs_review is False
        assert mismatched.parse_confidence == 1.0

        # Impossible summary date does not block later matching row.
        impossible_row = _BARE_SUMMARY_ROW.replace("116/03/11", "116/02/31")
        recovered = _parse_text_pages(
            _bare_summary_page1(),
            f"{impossible_row}\n{_BARE_SUMMARY_ROW}",
            "$4,870( ) $1,200( )",
        )
        assert recovered.closing_date == date(2027, 3, 11)

    def test_accepts_valid_minimum_payment_layouts(self):
        cases = [
            (
                "without-last-page-pair",
                (_bare_summary_page1(intervening_lines=()), _BARE_TRANSACTION_PAGE, ""),
            ),
            (
                "after-rate-month-line",
                (_bare_summary_page1(), _BARE_TRANSACTION_PAGE, "$4,870( ) $1,200( )"),
            ),
            ("one-page-statement", (_bare_summary_page1(),)),
        ]
        for label, pages in cases:
            result = _parse_text_pages(*pages)
            assert result.min_payment == 1200, f"case {label!r}: min_payment"
            assert result.total_amount == 4870, f"case {label!r}: total_amount"

    def test_invalid_minimum_payment_sources_leave_value_null(self):
        cases = [
            ("no-marker", _bare_summary_page1(marker_line=""), "$4,870( ) $1,200( )"),
            (
                "non-numeric-payment",
                _bare_summary_page1(payment_line="最低應繳"),
                "$4,870( ) $1,200( )",
            ),
            (
                "min-above-total-with-pair",
                _bare_summary_page1(payment_line="4,900 ( )"),
                "$4,870( ) $4,900( )",
            ),
            ("mismatched-last-page-min", _bare_summary_page1(), "$4,870( ) $1,201( )"),
            (
                "mismatched-marker-total",
                _bare_summary_page1(marker_line="( ) 4,871 3.9%"),
                "$4,870( ) $1,200( )",
            ),
            (
                "one-non-ym-intervening",
                _bare_summary_page1(intervening_lines=("116/03/11",)),
                "$4,870( ) $1,200( )",
            ),
            (
                "two-intervening-lines",
                _bare_summary_page1(intervening_lines=("116/03", "116/03")),
                "$4,870( ) $1,200( )",
            ),
            (
                "min-above-total-no-pair",
                _bare_summary_page1(payment_line="4,900 ( )"),
                "",
            ),
            (
                "mismatched-last-page-total",
                _bare_summary_page1(),
                "$4,869( ) $1,200( )",
            ),
        ]
        for label, page1, last_page in cases:
            result = _parse_text_pages(page1, _BARE_TRANSACTION_PAGE, last_page)
            assert result.min_payment is None, f"case {label!r}: min_payment"
            assert result.total_amount == 4870, f"case {label!r}: total"
            assert result.due_date == date(2027, 3, 22), f"case {label!r}: due_date"
            assert result.needs_review is False, f"case {label!r}: needs_review"
            assert result.parse_confidence == 1.0, f"case {label!r}: confidence"


class TestUnreadableMerchant:
    def test_unreadable_placeholder_quality_findings_and_readable_cases(self, caplog):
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
        assessed = assess_parse_result(
            result, method="rules", bank_checks=CtbcV1Parser().quality_checks
        ).result
        assert assessed.findings[0].blocking is False
        _assert_unreadable_quality_finding(result, 5)
        assert [
            record.getMessage()
            for record in caplog.records
            if "unreadable_count=" in record.getMessage()
        ] == [
            "CTBC transactions have unreadable merchants: "
            "unreadable_count=5 total_transaction_count=5"
        ]

        # Labeled empty description is counted for review.
        labeled_page = make_mock_page(
            CTBC_FIRST_PAGE_TEXT,
            tables=[[CTBC_TABLE_HEADER_ROW, ["03/01", "03/03", "1234", "", "100"]]],
        )
        labeled_result = _parse_mock_pages(labeled_page)
        assert len(labeled_result.transactions) == 1
        assert labeled_result.transactions[0].merchant == "商家名稱無法辨識"
        _assert_unreadable_quality_finding(labeled_result, 1)

        # Replaces only empty merchants and keeps single-letter merchant.
        mixed_result = _parse_text_pages(
            CTBC_ROC_FIRST_PAGE_TEXT,
            "116/02/04 116/02/06 A 91 0000 TW\n116/02/04 116/02/06 52 0000 TW",
        )
        assert [item.merchant for item in mixed_result.transactions] == [
            "A",
            "商家名稱無法辨識",
        ]
        _assert_unreadable_quality_finding(mixed_result, 1)

        # Readable merchants need no merchant review.
        readable = _parse_text_pages(
            CTBC_ROC_FIRST_PAGE_TEXT,
            "116/02/04 116/02/06 A 91 0000 TW",
        )
        assert len(readable.transactions) == 1
        assert readable.transactions[0].merchant == "A"
        assert readable.needs_review is False
        assert readable.review_reasons == ()
        assert CtbcV1Parser().quality_checks(readable) == ()
        _assert_unreadable_quality_finding(readable, 0)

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
        page.to_image.assert_called_once_with(resolution=300)
        page.words.assert_called_once_with()
        assert [
            call.args[0]
            for call in page.to_image.return_value.original.crop.call_args_list
        ] == [
            (80.0, 100.0 + i * 20.0, 130.0, 112.0 + i * 20.0)
            for i in range(len(row_words))
        ]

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
        crop = page.to_image.return_value.original.crop
        assert [call.args[0] for call in crop.call_args_list] == [
            (80, 100, 130, 112),
            (90, 120, 150, 132),
            (105, 140, 180, 152),
        ]

    def test_cell_geometry_unavailable_logs_reason(self, caplog):
        from ccas.parser.banks.ctbc_v1 import _description_cell_bbox

        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        for label, mutate, expected_reason in [
            (
                "no-row-words",
                lambda p: setattr(p.words, "return_value", []),
                "no_row_words",
            ),
            (
                "degenerate-box",
                lambda p: p.words.return_value[2].__setitem__("x0", 70.0),
                "degenerate_box",
            ),
        ]:
            caplog.clear()
            page = make_mock_page(
                CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
            )
            _set_roc_row_geometry(page, [("115/02/09", "115/02/11", "28")])
            mutate(page)
            with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True):
                result = _parse_mock_pages(page)
            assert result.transactions[0].merchant == "商家名稱無法辨識", (
                f"case {label!r}"
            )
            assert [
                record.getMessage()
                for record in caplog.records
                if "reason=" in record.getMessage()
            ] == [
                f"CTBC description-cell geometry unavailable: page=1 row=1 "
                f"reason={expected_reason}"
            ], f"case {label!r}: log mismatch"

        caplog.clear()
        match = _RE_TRANSACTION_LINE_ROC.search("115/02/09 115/02/11 28 6713 TW")
        assert match is not None
        assert (
            _description_cell_bbox([], match, None, page_number=4, row_index=7) is None
        )
        assert [record.getMessage() for record in caplog.records] == [
            "CTBC description-cell geometry unavailable: page=4 row=7 "
            "reason=no_position"
        ]

    def test_empty_and_header_like_ocr_results(self):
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

        # Header-like cell OCR text does not drop the row.
        header_page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        _set_roc_row_geometry(header_page, [("115/02/09", "115/02/11", "28")])
        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                return_value="帳單分期",
            ),
        ):
            header_result = _parse_mock_pages(header_page)
        assert len(header_result.transactions) == 1
        assert header_result.transactions[0].amount == 28

    def test_ocr_unavailable_and_inline_description_skip_cell_ocr(self):
        unavail_page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        _set_roc_row_geometry(unavail_page, [("115/02/09", "115/02/11", "28")])
        with (
            patch(
                "ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=False
            ) as ocr_available,
            patch("ccas.parser.banks.ctbc_v1.extract_text_from_image") as ocr_text,
        ):
            result = _parse_mock_pages(unavail_page)
        assert result.transactions[0].merchant == "商家名稱無法辨識"
        _assert_unreadable_quality_finding(result, 1)
        unavail_page.crop.assert_not_called()
        unavail_page.search.assert_not_called()
        unavail_page.words.assert_not_called()
        unavail_page.to_image.assert_not_called()
        ocr_text.assert_not_called()
        ocr_available.assert_called_once_with()

        inline_page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 A 28 6713 TW"
        )
        with patch("ccas.parser.banks.ctbc_v1.extract_text_from_image") as ocr_text2:
            inline_result = _parse_mock_pages(inline_page)
        assert inline_result.transactions[0].merchant == "A"
        ocr_text2.assert_not_called()
        inline_page.crop.assert_not_called()
        inline_page.to_image.assert_not_called()
        inline_page.words.assert_not_called()

    def test_cell_ocr_failures_log_and_do_not_block_later_rows(self, caplog):
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        # 1. OCR extraction failure on row 1.
        rows2 = [
            "115/02/09 115/02/11 28 6713 TW",
            "115/02/12 115/02/23 75 6713 TW",
        ]
        geom2 = [("115/02/09", "115/02/11", "28"), ("115/02/12", "115/02/23", "75")]
        page_ocr = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows2))
        _set_roc_row_geometry(page_ocr, geom2)
        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                side_effect=[RuntimeError("synthetic OCR failure"), "Recovered name"],
            ),
        ):
            res_ocr = _parse_mock_pages(page_ocr)
        assert [i.merchant for i in res_ocr.transactions] == [
            "商家名稱無法辨識",
            "Recovered name",
        ]
        _assert_unreadable_quality_finding(res_ocr, 1)
        assert [
            r.getMessage()
            for r in caplog.records
            if "description-cell OCR failed" in r.getMessage()
        ] == ["CTBC description-cell OCR failed: page=1 row=1 error_type=RuntimeError"]

        # 2. Page render failure on row 1.
        caplog.clear()
        page_render = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows2))
        _set_roc_row_geometry(page_render, geom2)
        rendered_page = page_render.to_image.return_value
        page_render.to_image.side_effect = [
            RuntimeError("first render failed"),
            rendered_page,
        ]
        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                return_value="Recovered merchant",
            ),
        ):
            res_render = _parse_mock_pages(page_render)
        assert [i.merchant for i in res_render.transactions] == [
            "商家名稱無法辨識",
            "Recovered merchant",
        ]
        render_failures = [
            r for r in caplog.records if "description-cell OCR failed" in r.getMessage()
        ]
        assert len(render_failures) == 1
        assert (
            render_failures[0].getMessage()
            == "CTBC description-cell OCR failed: page=1 row=1 error_type=RuntimeError"
        )
        assert render_failures[0].exc_info is not None

        # 3. Crop failure on row 1.
        caplog.clear()
        rows3 = [*rows2, "115/02/15 115/02/23 228 6713 TW"]
        geom3 = [*geom2, ("115/02/15", "115/02/23", "228")]
        page_crop = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows3))
        _set_roc_row_geometry(page_crop, geom3)
        page_crop.to_image.return_value.original.crop.side_effect = [
            ValueError("bad crop"),
            MagicMock(),
            MagicMock(),
        ]
        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                side_effect=["Second", "Third"],
            ),
        ):
            res_crop = _parse_mock_pages(page_crop)
        assert [i.merchant for i in res_crop.transactions] == [
            "商家名稱無法辨識",
            "Second",
            "Third",
        ]
        crop_failures = [
            r for r in caplog.records if "description-cell OCR failed" in r.getMessage()
        ]
        assert len(crop_failures) == 1
        assert (
            crop_failures[0].getMessage()
            == "CTBC description-cell OCR failed: page=1 row=1 error_type=ValueError"
        )
        assert crop_failures[0].exc_info is not None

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

    def test_matched_merchant_image_paths(self, caplog):
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        # 1. Matched merchant image succeeds without triggering cell OCR.
        ok_page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        ok_page.images = [
            {"x0": 125.0, "x1": 155.0, "width": 40.0, "top": 100.0, "bottom": 110.0}
        ]
        ok_page.search.return_value = [{"top": 100.0, "bottom": 112.0}]
        with (
            patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_text_from_image",
                return_value="Image merchant",
            ) as ocr_text,
        ):
            ok_res = _parse_mock_pages(ok_page)
        assert ok_res.transactions[0].merchant == "Image merchant"
        assert ok_res.needs_review is False
        assert ocr_text.call_count == 1
        ok_page.crop.assert_called_once_with((125.0, 100.0, 155.0, 110.0))
        ok_page.words.assert_not_called()

        # 2. Merchant image failure keeps legacy warning and traceback.
        caplog.clear()
        fail_page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT + "\n115/02/09 115/02/11 28 6713 TW"
        )
        fail_page.images = [
            {"x0": 125.0, "x1": 155.0, "width": 40.0, "top": 100.0, "bottom": 110.0}
        ]
        fail_page.search.return_value = [{"top": 100.0, "bottom": 112.0}]
        fail_page.crop.side_effect = ValueError("sensitive image failure")
        with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True):
            fail_res = _parse_mock_pages(fail_page)
        assert fail_res.transactions[0].merchant == "商家名稱無法辨識"
        failure_records = [
            r for r in caplog.records if "商戶圖片 OCR 失敗" in r.getMessage()
        ]
        assert len(failure_records) == 1
        assert failure_records[0].getMessage() == "商戶圖片 OCR 失敗: x=125 y=100"
        assert failure_records[0].exc_info is not None

        # 3. OCR merchant stays readable beside an empty merchant row.
        beside_page = make_mock_page(
            CTBC_ROC_FIRST_PAGE_TEXT
            + "\n115/02/09 115/02/11 28 6713 TW"
            + "\n115/02/12 115/02/23 75 6713 TW"
        )
        beside_page.images = [
            {"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0}
        ]
        beside_page.search.return_value = [
            {"top": 100.0, "bottom": 110.0},
            {"top": 120.0, "bottom": 130.0},
        ]
        with patch(
            "ccas.parser.banks.ctbc_v1._ocr_merchant_image",
            return_value="OCR MARKET",
        ):
            beside_res = _parse_mock_pages(beside_page)
        assert [item.merchant for item in beside_res.transactions] == [
            "OCR MARKET",
            "商家名稱無法辨識",
        ]
        _assert_unreadable_quality_finding(beside_res, 1)


# -- _extract_transactions tests --


class TestExtractTransactions:
    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [CTBC_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_extracts_table_transactions_comma_and_multi_page(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser, self._make_pages_with_table(CTBC_TRANSACTION_ROWS), 2026, 3
        )
        assert len(txns) == 3
        assert txns[0].merchant == "全聯福利中心"
        assert txns[0].amount == 350
        assert txns[0].trans_date == date(2026, 3, 1)
        assert txns[0].posting_date == date(2026, 3, 3)
        assert txns[0].card_last4 == "1234"

        inst = parse_fixture_transactions(
            parser, self._make_pages_with_table([CTBC_INSTALLMENT_ROW]), 2026, 3
        )
        assert len(inst) == 1
        assert inst[0].amount == 1250

        table1 = [CTBC_TABLE_HEADER_ROW, CTBC_TRANSACTION_ROWS[0]]
        table2 = [CTBC_TABLE_HEADER_ROW, CTBC_TRANSACTION_ROWS[1]]
        multi = parse_fixture_transactions(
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
        assert len(multi) == 2

    def test_returns_empty_for_no_tables_and_skips_malformed_row(self, caplog):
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
        bad = parse_fixture_transactions(
            parser, self._make_pages_with_table([bad_row]), 2026, 3
        )
        assert len(bad) == 0
        assert "跳過" in caplog.text or "warning" in caplog.text.lower()


# -- parse full flow tests --


class TestParse:
    def test_parse_returns_complete_result(self):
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

    def test_garbled_statement_reads_payment_and_closing_date_before_ocr(self) -> None:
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


# -- ROC format transaction tests (real CTBC PDFs) --


class TestExtractTransactionsRoc:
    def test_extracts_roc_and_single_char_inline_transactions(self):
        parser = _make_parser()

        txns = parse_fixture_transactions(
            parser,
            cast(list[StatementPage], [make_mock_page(CTBC_ROC_TXN_PAGE_TEXT)]),
            2026,
            3,
        )
        assert len(txns) == 4
        assert txns[0].trans_date == date(2026, 2, 9)
        assert txns[0].posting_date == date(2026, 2, 11)
        assert txns[0].amount == 28
        assert txns[0].card_last4 == "6713"
        assert txns[0].merchant == "商家名稱無法辨識"

        inline = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [make_mock_page("114/09/03 114/09/05 A 123 5678 TW\n")],
            ),
            2025,
            3,
        )
        assert len(inline) == 1
        assert inline[0].trans_date == date(2025, 9, 3)
        assert inline[0].posting_date == date(2025, 9, 5)
        assert inline[0].merchant == "A"
        assert inline[0].amount == 123
        assert inline[0].card_last4 == "5678"

    def test_inline_merchant_precedence_and_alignment_with_images(self, caplog):
        parser = _make_parser()
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        # Inline merchant takes precedence over image.
        prec_page = make_mock_page("114/09/03 114/09/05 INLINE MARKET 123 5678 TW\n")
        prec_page.images = [{"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0}]
        prec_page.search.return_value = [{"top": 100.0, "bottom": 110.0}]
        with patch(
            "ccas.parser.banks.ctbc_v1._ocr_merchant_image",
            return_value="OCR MERCHANT",
        ):
            prec_txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [prec_page]), 2025, 3
            )
        assert len(prec_txns) == 1
        assert prec_txns[0].merchant == "INLINE MARKET"
        assert prec_txns[0].amount == 123

        # Inline row without image does not shift other image merchants.
        align_page = make_mock_page(
            "114/09/01 114/09/02 10 1234 TW\n"
            "114/09/03 114/09/04 INLINE COFFEE SHOP 20 1234 TW\n"
            "114/09/05 114/09/06 30 1234 TW\n"
        )
        align_page.images = [
            {"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0},
            {"x0": 125.0, "width": 40.0, "top": 140.0, "bottom": 150.0},
        ]
        align_page.search.return_value = [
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
            align_txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [align_page]), 2025, 3
            )
        assert [txn.merchant for txn in align_txns] == [
            "FIRST IMAGE MERCHANT",
            "INLINE COFFEE SHOP",
            "LAST IMAGE MERCHANT",
        ]
        assert [txn.amount for txn in align_txns] == [10, 20, 30]

        # All matched rows and images log no warning.
        caplog.clear()
        matched_page = make_mock_page(
            "114/09/01 114/09/02 10 1234 TW\n114/09/03 114/09/04 20 1234 TW\n"
        )
        matched_page.images = [
            {"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0},
            {"x0": 125.0, "width": 40.0, "top": 120.0, "bottom": 130.0},
        ]
        matched_page.search.return_value = [
            {"top": 100.0, "bottom": 110.0},
            {"top": 120.0, "bottom": 130.0},
        ]
        with patch(
            "ccas.parser.banks.ctbc_v1._ocr_merchant_image",
            side_effect=["FIRST MERCHANT", "SECOND MERCHANT"],
        ):
            matched_txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [matched_page]), 2025, 3
            )
        assert [txn.merchant for txn in matched_txns] == [
            "FIRST MERCHANT",
            "SECOND MERCHANT",
        ]
        warning_messages = [
            record.getMessage()
            for record in caplog.records
            if record.name == "ccas.parser.banks.ctbc_v1"
            and record.levelname == "WARNING"
            and "找不到摘要列" not in record.getMessage()
        ]
        assert warning_messages == []

    def test_roc_image_matching_warnings_and_no_image_fallback(self, caplog):
        parser = _make_parser()
        caplog.set_level("WARNING", logger="ccas.parser.banks.ctbc_v1")

        def _ctbc_warnings() -> list[str]:
            return [
                record.getMessage()
                for record in caplog.records
                if record.name == "ccas.parser.banks.ctbc_v1"
                and record.levelname == "WARNING"
                and "找不到摘要列" not in record.getMessage()
            ]

        # 1. Unmatched row + unused merchant image.
        unmatched_page = make_mock_page(
            "114/09/01 114/09/02 INLINE MARKET 10 1234 TW\n"
            "114/09/03 114/09/04 20 1234 TW\n"
        )
        unmatched_page.images = [
            {"x0": 125.0, "width": 40.0, "top": 180.0, "bottom": 190.0}
        ]
        unmatched_page.search.return_value = [
            {"top": 100.0, "bottom": 110.0},
            {"top": 120.0, "bottom": 130.0},
        ]
        with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True):
            txns1 = parse_fixture_transactions(
                parser, cast(list[StatementPage], [unmatched_page]), 2025, 3
            )
        assert [txn.merchant for txn in txns1] == ["INLINE MARKET", "商家名稱無法辨識"]
        assert _ctbc_warnings() == [
            "CTBC description-cell geometry unavailable: page=1 row=2 "
            "reason=no_row_words",
            "CTBC ROC merchant image matching incomplete: page=1, "
            "unmatched_rows=1, unused_images=1",
            "CTBC transactions have unreadable merchants: unreadable_count=1 "
            "total_transaction_count=2",
        ]

        # 2. Matches vs search positions count mismatch.
        caplog.clear()
        mismatch_page = make_mock_page(
            "114/09/01 114/09/02 10 1234 TW\n114/09/03 114/09/04 20 1234 TW\n"
        )
        mismatch_page.images = [
            {"x0": 125.0, "width": 40.0, "top": 100.0, "bottom": 110.0}
        ]
        mismatch_page.search.return_value = [{"top": 100.0, "bottom": 110.0}]
        with patch("ccas.parser.banks.ctbc_v1._ocr_merchant_image", return_value=""):
            txns2 = parse_fixture_transactions(
                parser, cast(list[StatementPage], [mismatch_page]), 2025, 3
            )
        assert [txn.merchant for txn in txns2] == [
            "商家名稱無法辨識",
            "商家名稱無法辨識",
        ]
        assert (
            "CTBC ROC search position count mismatch: page=1, matches=2, positions=1"
            in [record.getMessage() for record in caplog.records]
        )

        # 3. No-image fallback with OCR unavailable warns only about unreadable count.
        caplog.clear()
        no_img_page = make_mock_page("114/09/01 114/09/02 10 1234 TW\n")
        with patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=False):
            txns3 = parse_fixture_transactions(
                parser, cast(list[StatementPage], [no_img_page]), 2025, 3
            )
        assert len(txns3) == 1
        assert txns3[0].merchant == "商家名稱無法辨識"
        assert _ctbc_warnings() == [
            "CTBC transactions have unreadable merchants: unreadable_count=1 "
            "total_transaction_count=1"
        ]

    def test_skips_non_transaction_and_malformed_roc_lines(self):
        parser = _make_parser()
        for label, text in [
            (
                "summary-and-payment",
                "115/03/10 3,292 2,967 0 3,292 0 +2,967\n115/03/02 -3,292\n",
            ),
            ("invalid-roc-date", "999/99/99 999/99/99 100 1234 TW\n"),
        ]:
            txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [make_mock_page(text)]), 2026, 3
            )
            assert len(txns) == 0, f"case {label!r}: expected 0 txns, got {txns}"

    def test_filters_non_transaction_merchant_without_shifting_alignment(self):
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
        assert [(t.merchant, t.amount) for t in txns] == [
            ("全聯福利中心", 75),
            ("統一超商", 150),
        ]


class TestExtractTransactionsRocIssue211:
    """Issue #211: ROC rows with signed amounts or optional card/country columns."""

    def test_parses_roc_transaction_shapes_and_tolerant_tails(self):
        parser = _make_parser()
        cases = [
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
            ("115/01/15 115/01/19 SHOP 100 6713 TW TWD", 100, "SHOP", "6713"),
            ("115/01/15 115/01/19 SHOP 100 6713 TW 備註", 100, "SHOP", "6713"),
            ("115/01/15 115/01/19 SHOP 100 6713 TW", 100, "SHOP", "6713"),
        ]
        for line, expected_amount, expected_merchant, expected_card_last4 in cases:
            txns = parse_fixture_transactions(
                parser,
                cast(list[StatementPage], [make_mock_page(f"{line}\n")]),
                2026,
                3,
            )
            assert len(txns) == 1, f"case {line!r}: expected 1 txn"
            assert txns[0].amount == expected_amount, f"case {line!r}: amount"
            assert txns[0].currency == "TWD", f"case {line!r}: currency"
            assert txns[0].card_last4 == expected_card_last4, f"case {line!r}: card"
            if expected_merchant is not None:
                assert expected_merchant in txns[0].merchant, f"case {line!r}: merchant"

    def test_ignores_single_date_and_summary_rows(self):
        parser = _make_parser()
        for line in (
            "115/01/28 -177",
            "115/02/10 177 3,401 0 177 109 +3,292",
            "115/02/28 90156xx4758x 3,292",
        ):
            txns = parse_fixture_transactions(
                parser,
                cast(list[StatementPage], [make_mock_page(f"{line}\n")]),
                2026,
                3,
            )
            assert txns == (), f"case {line!r}: expected empty, got {txns}"

        mixed = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [make_mock_page("115/01/28 -177\n110/07/08 110/07/09 -153\n")],
            ),
            2026,
            3,
        )
        assert [t.amount for t in mixed] == [-153]

    def test_reconciles_rows_consecutive_same_date_and_installment_principal(self):
        parser = _make_parser()

        summary_mixed = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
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
                ],
            ),
            2026,
            3,
        )
        assert [txn.amount for txn in summary_mixed] == [54, 195, -109, 1800]

        same_date = parse_fixture_transactions(
            parser,
            cast(
                list[StatementPage],
                [
                    make_mock_page(
                        "\n".join(
                            [
                                "107/05/28 107/06/08 150",
                                "107/05/28 107/06/08 6,226",
                                "107/05/09 107/05/11 128 6149 TW",
                            ]
                        )
                    )
                ],
            ),
            2018,
            3,
        )
        assert [txn.amount for txn in same_date] == [150, 6226, 128]

        inst_page = make_mock_page("107/05/28 107/06/08 150\n107/05/28 107/06/08 6,226")
        with patch(
            "ccas.parser.banks.ctbc_v1._match_merchant_to_transaction",
            side_effect=["帳分利息", "帳單分期"],
        ):
            inst_txns = parse_fixture_transactions(
                parser, cast(list[StatementPage], [inst_page]), 2018, 3
            )
        assert [txn.amount for txn in inst_txns] == [150, 6226]
        assert inst_txns[1].merchant == "帳單分期"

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


# -- OCR normalization, refund negation, and helper unit tests --


class TestNormalizeOcrMerchant:
    """Tests for the unified normalize_ocr_merchant SSOT (ocr_postprocess)."""

    def test_normalizes_known_ocr_errors(self):
        from ccas.parser.banks.ctbc.ocr_postprocess import normalize_ocr_merchant

        cases = [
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
        ]
        for raw, expected in cases:
            actual = normalize_ocr_merchant(raw)
            assert actual == expected, (
                f"case {raw!r}: expected {expected!r}, got {actual!r}"
            )


# internal seam


class TestDueDateRocWindow:
    """_extract_due_date_roc 候選範圍驗證（取代脆弱的 matches[-1]）。"""

    def test_extract_due_date_roc_window_cases(self):
        from ccas.parser.banks.ctbc_v1 import _extract_due_date_roc

        cases = [
            ("single-date", "$1,000 115/03/28\n", date(2026, 3, 28)),
            (
                "trailing-out-of-window-noise",
                "$1,000 115/03/28\n備註 115/05/20\n",
                date(2026, 3, 28),
            ),
            ("no-candidate-in-window", "115/01/05\n", None),
        ]
        for label, text, expected in cases:
            actual = _extract_due_date_roc(text, "2026-03")
            assert actual == expected, (
                f"case {label!r}: expected {expected}, got {actual}"
            )


class TestRefundNegation:
    """CTBC 退款 / 貸方明細應保留為負數（與 refund_policy 一致）。"""

    def _make_pages_with_table(self, rows: list[list[str]]) -> list[StatementPage]:
        table = [CTBC_TABLE_HEADER_ROW, *rows]
        page = make_mock_page("", tables=[table])
        return cast(list[StatementPage], [page])

    def test_labeled_refund_and_normal_purchase_signs(self):
        parser = _make_parser()
        cases = [
            (
                "refund-merchant",
                ["03/01", "03/03", "1234", "退款-某商店", "500"],
                "退款-某商店",
                -500,
            ),
            (
                "accounting-parens",
                ["03/01", "03/03", "1234", "一般消費", "(500)"],
                "一般消費",
                -500,
            ),
            (
                "empty-merchant-parens",
                ["03/01", "03/03", "1234", "", "(500)"],
                "商家名稱無法辨識",
                -500,
            ),
            (
                "normal-purchase",
                ["03/01", "03/03", "1234", "全聯福利中心", "350"],
                "全聯福利中心",
                350,
            ),
        ]
        for label, row, expected_merchant, expected_amount in cases:
            txns = parse_fixture_transactions(
                parser, self._make_pages_with_table([row]), 2026, 3
            )
            assert len(txns) == 1, f"case {label!r}: expected 1 txn"
            assert txns[0].merchant == expected_merchant, f"case {label!r}: merchant"
            assert txns[0].amount == expected_amount, f"case {label!r}: amount"
            if label == "empty-merchant-parens":
                assert is_refund_merchant(txns[0].merchant) is False
                assert _is_non_transaction_merchant(txns[0].merchant) is False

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


class TestHelpers:
    """Tests for _is_non_transaction_merchant, _is_garbled, and page1 extractors."""

    def test_is_non_transaction_merchant(self):
        for merchant in ("消費暨收費摘要表", "帳單分期入帳", "帳單分期"):
            assert _is_non_transaction_merchant(merchant) is True, (
                f"header {merchant!r}"
            )
        for merchant in ("全聯福利中心", "統一超商", "本行扣繳", ""):
            assert _is_non_transaction_merchant(merchant) is False, f"real {merchant!r}"

    def test_is_garbled(self):
        from ccas.parser.banks.ctbc_v1 import _is_garbled

        cases = [
            ("garbled", CTBC_GARBLED_TEXT, True),
            ("clean", CTBC_ROC_FIRST_PAGE_TEXT, False),
            ("empty", "", False),
            ("few-cid-tokens", "(cid:1)(cid:2)(cid:3)", False),
        ]
        for label, text, expected in cases:
            assert _is_garbled(text) is expected, f"case {label!r}"

    def test_extract_total_amount_page1(self):
        from ccas.parser.banks.ctbc_v1 import _extract_total_amount_page1

        zero_res = _extract_total_amount_page1(CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT)
        assert zero_res == 0
        # "80,000" appears on page 1 without a rate% suffix — must not match it.
        assert zero_res != 80000

        nonzero_text = (
            "115 03 1 / 3\n402\n115/04 7.7\ni APP\n80,000\n"
            "/ 80,000/ 80,000\n( ) 2,967 7.7%\n115/04\n1,000 ( )\n"
        )
        assert _extract_total_amount_page1(nonzero_text) == 2967
        assert _extract_total_amount_page1("no useful content here") is None

    def test_extract_due_date_page1(self):
        from ccas.parser.banks.ctbc_v1 import _extract_due_date_page1

        cases = [
            (
                "ym-defaults-day28-estimated",
                CTBC_ROC_ZERO_BALANCE_PAGE1_TEXT,
                (date(2024, 1, 28), True),
            ),
            ("no-roc-date", "no dates here", None),
            (
                "full-roc-date-not-estimated",
                "113/01 7.58\n繳款截止日 113/01/20\n",
                (date(2024, 1, 20), False),
            ),
        ]
        for label, text, expected in cases:
            actual = _extract_due_date_page1(text)
            assert actual == expected, (
                f"case {label!r}: expected {expected}, got {actual}"
            )
