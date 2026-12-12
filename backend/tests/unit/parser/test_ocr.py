"""OCR module unit tests.

Tests is_ocr_available() and extract_text_from_image() with mocked tesseract.
"""

from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from ccas.parser import ocr
from ccas.parser.candidate_gate import Accepted, Rejected, evaluate_candidate
from ccas.parser.pages import StatementPages

pytestmark = pytest.mark.real_ocr_probe


@pytest.fixture(autouse=True)
def _reset_ocr_cache():
    """Reset cached OCR availability between tests."""
    ocr.is_ocr_available.cache_clear()
    yield
    ocr.is_ocr_available.cache_clear()


class TestIsOcrAvailable:
    @patch("shutil.which", return_value="/usr/bin/tesseract")
    def test_available_when_installed(self, mock_which):
        assert ocr.is_ocr_available() is True

    @patch("shutil.which", return_value=None)
    def test_unavailable_when_not_installed(self, mock_which):
        assert ocr.is_ocr_available() is False

    @patch("shutil.which", return_value=None)
    def test_logs_warning_once(self, mock_which, caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger="ccas.parser.ocr"):
            ocr.is_ocr_available()
            # Second call returns cached result; no duplicate warning
            ocr.is_ocr_available()

        warn_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warn_records) == 1
        assert "tesseract 未安裝" in warn_records[0].message

    @patch("shutil.which", return_value="/usr/bin/tesseract")
    def test_result_is_cached(self, mock_which):
        assert ocr.is_ocr_available() is True
        assert ocr.is_ocr_available() is True
        # shutil.which called only once due to functools.cache
        mock_which.assert_called_once()


class TestExtractBoxesFromImage:
    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_returns_characters_with_left_and_right_edges(self, mock_avail):
        img = Image.new("L", (100, 40))
        boxes = "甲 10 5 30 35 0\nA 34 5 44 30 0\nB 46 5 56 30 0\n"
        with patch("pytesseract.image_to_boxes", return_value=boxes) as mock_boxes:
            result = ocr.extract_boxes_from_image(img)

        assert result == [
            ocr.OcrBox("甲", 10, 30),
            ocr.OcrBox("A", 34, 44),
            ocr.OcrBox("B", 46, 56),
        ]
        mock_boxes.assert_called_once_with(img, lang="chi_tra", config="--psm 7")

    @patch("ccas.parser.ocr.is_ocr_available", return_value=False)
    def test_returns_nothing_when_unavailable(self, mock_avail):
        with patch("pytesseract.image_to_boxes") as mock_boxes:
            assert ocr.extract_boxes_from_image(Image.new("L", (10, 10))) == []
        mock_boxes.assert_not_called()

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_failure_is_logged_and_returns_nothing(self, mock_avail, caplog):
        with patch("pytesseract.image_to_boxes", side_effect=RuntimeError("crash")):
            with caplog.at_level("WARNING", logger="ccas.parser.ocr"):
                result = ocr.extract_boxes_from_image(Image.new("L", (10, 10)))

        assert result == []
        assert any("OCR 字框辨識失敗" in r.message for r in caplog.records)

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_malformed_lines_are_skipped(self, mock_avail):
        with patch("pytesseract.image_to_boxes", return_value="A 1 2\nB 4 0 9 9 0\n"):
            result = ocr.extract_boxes_from_image(Image.new("L", (10, 10)))

        assert result == [ocr.OcrBox("B", 4, 9)]


class TestExtractTextFromImage:
    @patch("ccas.parser.ocr.is_ocr_available", return_value=False)
    def test_returns_empty_when_unavailable(self, mock_avail):
        img = Image.new("RGB", (100, 20))
        result = ocr.extract_text_from_image(img)
        assert result == ""

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_returns_stripped_text(self, mock_avail):
        img = Image.new("RGB", (100, 20))
        with patch("pytesseract.image_to_string", return_value="  統一超商  \n"):
            result = ocr.extract_text_from_image(img)
        assert result == "統一超商"

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_returns_empty_on_error(self, mock_avail, caplog):
        import logging

        img = Image.new("RGB", (100, 20))
        with patch(
            "pytesseract.image_to_string",
            side_effect=RuntimeError("tesseract crash"),
        ):
            with caplog.at_level(logging.WARNING, logger="ccas.parser.ocr"):
                result = ocr.extract_text_from_image(img)

        assert result == ""
        assert any("OCR 辨識失敗" in r.message for r in caplog.records)

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_uses_chi_tra_by_default(self, mock_avail):
        img = Image.new("RGB", (100, 20))
        with patch("pytesseract.image_to_string", return_value="test") as mock_ocr:
            ocr.extract_text_from_image(img)
        mock_ocr.assert_called_once_with(img, lang="chi_tra", config="--psm 7")

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_custom_language(self, mock_avail):
        img = Image.new("RGB", (100, 20))
        with patch("pytesseract.image_to_string", return_value="test") as mock_ocr:
            ocr.extract_text_from_image(img, lang="eng")
        mock_ocr.assert_called_once_with(img, lang="eng", config="--psm 7")

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_returns_empty_on_unexpected_ocr_error(self, mock_avail):
        img = Image.new("RGB", (100, 20))
        with patch("pytesseract.image_to_string", side_effect=ValueError("bad image")):
            assert ocr.extract_text_from_image(img) == ""

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_contextual_ocr_error_log_keeps_traceback(self, mock_avail, caplog):
        import logging

        img = Image.new("RGB", (100, 20))
        with patch(
            "pytesseract.image_to_string",
            side_effect=RuntimeError("sensitive OCR error"),
        ):
            with caplog.at_level(logging.WARNING, logger="ccas.parser.ocr"):
                result = ocr.extract_text_from_image(img, context="page=3 row=2")

        assert result == ""
        failure_records = [
            record for record in caplog.records if "OCR 辨識失敗" in record.getMessage()
        ]
        assert len(failure_records) == 1
        assert failure_records[0].getMessage() == (
            "OCR 辨識失敗: page=3 row=2 error_type=RuntimeError"
        )
        assert failure_records[0].exc_info is not None


class TestExtractTextFromPdf:
    @patch("ccas.parser.ocr.is_ocr_available", return_value=False)
    def test_returns_empty_when_tesseract_is_unavailable(self, mock_avail, tmp_path):
        with patch("ccas.parser.ocr.open_statement_pages") as open_pages:
            assert ocr.extract_text_from_pdf(tmp_path / "scan.pdf") == ""
        open_pages.assert_not_called()

    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_ocr_scanned_pages_in_order(self, mock_avail, tmp_path):
        page1 = MagicMock()
        page2 = MagicMock()
        pages = StatementPages([page1, page2], "scan.pdf")
        with (
            patch(
                "ccas.parser.ocr.open_statement_pages",
                return_value=nullcontext(pages),
            ),
            patch(
                "ccas.parser.ocr.extract_text_from_image",
                side_effect=["page 1", " page 2 "],
            ),
        ):
            assert ocr.extract_text_from_pdf(tmp_path / "scan.pdf") == "page 1\npage 2"


def test_parse_ocr_text_extracts_summary_with_non_rules_confidence() -> None:
    result = ocr.parse_ocr_text(
        "中國信託信用卡帳單\n帳單月份：2026年03月\n"
        "繳費截止日：2026/04/15\n本期應繳總額：NT$ 1,000",
        "CTBC",
    )

    assert result is not None
    verdict = evaluate_candidate(result, "ocr")
    assert isinstance(verdict, Accepted)
    result = verdict.candidate
    assert result.parse_method == "ocr"
    assert result.parse_confidence == 0.95
    assert result.needs_review is False


def test_parse_ocr_text_returns_low_confidence_for_missing_summary_field() -> None:
    result = ocr.parse_ocr_text("帳單月份：2026年03月\n本期應繳總額：NT$ 1,000", "CTBC")

    assert result is not None
    verdict = evaluate_candidate(result, "ocr")
    assert isinstance(verdict, Rejected)
    result = verdict.candidate
    assert result is not None
    assert result.parse_confidence < 0.85
    assert result.needs_review is True
