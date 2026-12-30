"""OCR module unit tests.

Tests is_ocr_available() and extract_text_from_image() with mocked tesseract.
"""

import logging
import subprocess
from contextlib import nullcontext
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from ccas.parser import ocr
from ccas.parser.candidate_gate import Accepted, evaluate_candidate
from ccas.parser.pages import StatementPages

pytestmark = pytest.mark.real_ocr_probe


@pytest.fixture(autouse=True)
def _reset_ocr_cache():
    """Reset cached OCR availability between tests."""
    ocr.is_ocr_available.cache_clear()
    yield
    ocr.is_ocr_available.cache_clear()


class TestIsOcrAvailable:
    def test_availability_caching_and_single_warning(self, caplog):
        with patch("shutil.which", return_value="/usr/bin/tesseract") as mock_which:
            assert ocr.is_ocr_available() is True
            assert ocr.is_ocr_available() is True
            mock_which.assert_called_once()

        ocr.is_ocr_available.cache_clear()
        with (
            patch("shutil.which", return_value=None),
            caplog.at_level(logging.WARNING, logger="ccas.parser.ocr"),
        ):
            assert ocr.is_ocr_available() is False
            # Second call returns cached result; no duplicate warning
            assert ocr.is_ocr_available() is False

        warn_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warn_records) == 1
        assert "tesseract 未安裝" in warn_records[0].message


class TestExtractBoxesFromImage:
    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_parses_valid_boxes_and_skips_malformed_lines(self, mock_avail):
        img = Image.new("L", (100, 40))
        boxes = "甲 10 5 30 35 0\nA 34 5 44 30 0\nB 46 5 56 30 0\n"
        with patch("ccas.parser.ocr.run_tesseract", return_value=boxes) as mock_boxes:
            result = ocr.extract_boxes_from_image(img)

        assert result == [
            ocr.OcrBox("甲", 10, 30),
            ocr.OcrBox("A", 34, 44),
            ocr.OcrBox("B", 46, 56),
        ]
        mock_boxes.assert_called_once_with(
            img,
            lang="chi_tra",
            config="--psm 7 -c tessedit_create_boxfile=1 batch.nochop makebox",
        )

        with patch(
            "ccas.parser.ocr.run_tesseract", return_value="A 1 2\nB 4 0 9 9 0\n"
        ):
            malformed_result = ocr.extract_boxes_from_image(Image.new("L", (10, 10)))
        assert malformed_result == [ocr.OcrBox("B", 4, 9)]

    def test_returns_empty_when_unavailable_or_on_error(self, caplog):
        with (
            patch("ccas.parser.ocr.is_ocr_available", return_value=False),
            patch("ccas.parser.ocr.run_tesseract") as mock_boxes,
        ):
            assert ocr.extract_boxes_from_image(Image.new("L", (10, 10))) == []
        mock_boxes.assert_not_called()

        with (
            patch("ccas.parser.ocr.is_ocr_available", return_value=True),
            patch("ccas.parser.ocr.run_tesseract", side_effect=RuntimeError("crash")),
            caplog.at_level("WARNING", logger="ccas.parser.ocr"),
        ):
            result = ocr.extract_boxes_from_image(Image.new("L", (10, 10)))

        assert result == []
        assert any("OCR 字框辨識失敗" in r.message for r in caplog.records)


class TestExtractTextFromImage:
    @patch("ccas.parser.ocr.is_ocr_available", return_value=True)
    def test_strips_text_and_respects_language(self, mock_avail):
        img = Image.new("RGB", (100, 20))
        with patch(
            "ccas.parser.ocr.run_tesseract", return_value="  統一超商  \n"
        ) as mock_ocr:
            assert ocr.extract_text_from_image(img) == "統一超商"
        mock_ocr.assert_called_once_with(img, lang="chi_tra", config="--psm 7")

        with patch(
            "ccas.parser.ocr.run_tesseract", return_value="test"
        ) as mock_ocr_eng:
            assert ocr.extract_text_from_image(img, lang="eng") == "test"
        mock_ocr_eng.assert_called_once_with(img, lang="eng", config="--psm 7")

    def test_returns_empty_when_unavailable_or_on_error(self, caplog):
        img = Image.new("RGB", (100, 20))
        with patch("ccas.parser.ocr.is_ocr_available", return_value=False):
            assert ocr.extract_text_from_image(img) == ""

        with patch("ccas.parser.ocr.is_ocr_available", return_value=True):
            with (
                patch(
                    "ccas.parser.ocr.run_tesseract",
                    side_effect=RuntimeError("tesseract crash"),
                ),
                caplog.at_level(logging.WARNING, logger="ccas.parser.ocr"),
            ):
                assert ocr.extract_text_from_image(img) == ""
            assert any("OCR 辨識失敗" in r.message for r in caplog.records)

            with patch(
                "ccas.parser.ocr.run_tesseract", side_effect=ValueError("bad image")
            ):
                assert ocr.extract_text_from_image(img) == ""

            caplog.clear()
            with (
                patch(
                    "ccas.parser.ocr.run_tesseract",
                    side_effect=RuntimeError("sensitive OCR error"),
                ),
                caplog.at_level(logging.WARNING, logger="ccas.parser.ocr"),
            ):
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


class TestRunTesseract:
    def test_image_and_text_use_pipes_only(self):
        done = subprocess.CompletedProcess([], 0, "統一超商".encode(), b"")
        with patch("subprocess.run", return_value=done) as run:
            text = ocr.run_tesseract(
                Image.new("L", (10, 10)), lang="chi_tra", config="--psm 7"
            )

        assert text == "統一超商"
        command = run.call_args.args[0]
        assert command == "tesseract stdin stdout -l chi_tra --psm 7".split()
        assert run.call_args.kwargs["input"].startswith(b"\x89PNG")

    def test_failure_raises_with_the_reason(self):
        done = subprocess.CompletedProcess([], 1, b"", b"missing language\n")
        with (
            patch("subprocess.run", return_value=done),
            pytest.raises(RuntimeError, match="exited with 1: missing language"),
        ):
            ocr.run_tesseract(Image.new("L", (10, 10)), lang="x", config="")


class TestExtractTextFromPdf:
    def test_unavailable_skips_open_and_available_ocrs_pages_in_order(self, tmp_path):
        with (
            patch("ccas.parser.ocr.is_ocr_available", return_value=False),
            patch("ccas.parser.ocr.open_statement_pages") as open_pages,
        ):
            assert ocr.extract_text_from_pdf(tmp_path / "scan.pdf") == ""
        open_pages.assert_not_called()

        pages = StatementPages([MagicMock(), MagicMock()], "scan.pdf")
        with (
            patch("ccas.parser.ocr.is_ocr_available", return_value=True),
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


def test_parse_ocr_text_valid_and_missing_required_fields() -> None:
    result = ocr.parse_ocr_text(
        "中國信託信用卡帳單\n帳單月份：2026年03月\n"
        "繳費截止日：2026/04/15\n本期應繳總額：NT$ 1,000",
        "CTBC",
    )

    assert result is not None
    verdict = evaluate_candidate(result, "ocr")
    assert isinstance(verdict, Accepted)
    accepted = verdict.candidate
    assert accepted.parse_method == "ocr"
    assert accepted.parse_confidence == 0.95
    assert accepted.needs_review is False

    incomplete_cases = [
        ("missing-total", "帳單月份：2026年03月\n繳費截止日：2026/04/15"),
        ("missing-due-date", "帳單月份：2026年03月\n本期應繳總額：NT$ 1,000"),
    ]
    for label, text in incomplete_cases:
        assert ocr.parse_ocr_text(text, "CTBC") is None, (
            f"case {label!r}: expected None"
        )


def test_ocr_statement_pdf_reports_unavailable(tmp_path):
    with (
        patch.object(ocr, "is_ocr_available", return_value=False),
        patch.object(ocr, "open_statement_pages") as opened,
    ):
        assert ocr.ocr_statement_pdf(tmp_path / "a.pdf") == ocr.PdfOcrResult(
            "", ocr.OcrFailure.UNAVAILABLE
        )
        opened.assert_not_called()


def test_ocr_statement_pdf_reports_failed_when_pdf_cannot_open(tmp_path):
    with (
        patch.object(ocr, "is_ocr_available", return_value=True),
        patch.object(ocr, "open_statement_pages", side_effect=OSError),
    ):
        assert ocr.ocr_statement_pdf(tmp_path / "a.pdf") == ocr.PdfOcrResult(
            "", ocr.OcrFailure.FAILED
        )


def _scan_two_pages(path, outcomes):
    pages = StatementPages([MagicMock(), MagicMock()], "a.pdf")
    with (
        patch.object(ocr, "is_ocr_available", return_value=True),
        patch.object(ocr, "open_statement_pages", return_value=nullcontext(pages)),
        patch.object(ocr, "extract_text_from_image", side_effect=outcomes) as extract,
    ):
        result = ocr.ocr_statement_pdf(path)
        assert extract.call_count == 2
        return result


def test_ocr_statement_pdf_reports_failed_when_every_page_errors(tmp_path):
    assert _scan_two_pages(
        tmp_path / "a.pdf", [RuntimeError, RuntimeError]
    ) == ocr.PdfOcrResult("", ocr.OcrFailure.FAILED)


def test_ocr_statement_pdf_reports_failed_when_one_page_errors_and_other_is_blank(
    tmp_path,
):
    assert _scan_two_pages(
        tmp_path / "a.pdf", [RuntimeError, "  "]
    ) == ocr.PdfOcrResult("", ocr.OcrFailure.FAILED)


def test_ocr_statement_pdf_no_text_has_no_failure(tmp_path):
    assert _scan_two_pages(tmp_path / "a.pdf", ["", "  "]) == ocr.PdfOcrResult("")


def test_ocr_statement_pdf_keeps_text_when_some_pages_fail(tmp_path):
    assert _scan_two_pages(
        tmp_path / "a.pdf", [RuntimeError, " page 2 "]
    ) == ocr.PdfOcrResult("page 2")


def test_extract_text_from_image_raise_on_error():
    image = Image.new("L", (1, 1))
    with (
        patch.object(ocr, "is_ocr_available", return_value=True),
        patch.object(ocr, "run_tesseract", side_effect=RuntimeError),
    ):
        with pytest.raises(RuntimeError):
            ocr.extract_text_from_image(image, raise_on_error=True)
        assert ocr.extract_text_from_image(image) == ""
