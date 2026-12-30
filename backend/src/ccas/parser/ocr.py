"""OCR support for PDF parser.

Provides optional tesseract OCR integration with graceful fallback
when tesseract is not installed.
"""

from __future__ import annotations

import functools
import io
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from PIL import Image

from ccas.parser.base import PdfInput
from ccas.parser.pages import open_statement_pages
from ccas.parser.result import ParseResult

logger = logging.getLogger(__name__)

# Makes tesseract print one line per character with its box, instead of text.
_BOX_OUTPUT = "-c tessedit_create_boxfile=1 batch.nochop makebox"


@functools.cache
def is_ocr_available() -> bool:
    """Check if tesseract OCR is installed and available.

    Result is cached for the process lifetime.
    Logs a WARNING once if tesseract is not found.
    """
    available = shutil.which("tesseract") is not None
    if not available:
        logger.warning(
            "tesseract 未安裝，商戶名稱 OCR 將略過。"
            "安裝方式：apt-get install tesseract-ocr tesseract-ocr-chi-tra"
        )
    return available


def run_tesseract(image: Image.Image, *, lang: str, config: str) -> str:
    """Return tesseract's output for ``image``, exchanged over pipes.

    Statement pages must not reach the disk. pytesseract writes them to
    temporary files, which stay behind when a timeout kills the process.
    """
    png = io.BytesIO()
    image.save(png, format="PNG")
    done = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", lang, *config.split()],
        input=png.getvalue(),
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        reason = done.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"tesseract exited with {done.returncode}: {reason}")
    return done.stdout.decode()


@dataclass(frozen=True, slots=True)
class OcrBox:
    """One recognised character and its horizontal extent in image pixels."""

    char: str
    x0: int
    x1: int


def extract_boxes_from_image(
    image: Image.Image,
    lang: str = "chi_tra",
    *,
    config: str = "--psm 7",
) -> list[OcrBox]:
    """Return tesseract's characters with their left and right pixel edges.

    Returns an empty list when tesseract is unavailable or fails (logged), so
    callers that use boxes only to check a reading can skip the check.
    """
    if not is_ocr_available():
        return []
    try:
        raw = run_tesseract(image, lang=lang, config=f"{config} {_BOX_OUTPUT}")
    except Exception as exc:  # noqa: BLE001 -- OCR backends raise varied exceptions
        logger.warning(
            "OCR 字框辨識失敗: error_type=%s", type(exc).__name__, exc_info=True
        )
        return []
    boxes: list[OcrBox] = []
    for line in raw.splitlines():
        fields = line.split(" ")
        if len(fields) < 6:
            continue
        try:
            boxes.append(OcrBox(fields[0], int(fields[1]), int(fields[3])))
        except ValueError:
            continue
    return boxes


def extract_text_from_image(
    image: Image.Image,
    lang: str = "chi_tra",
    *,
    config: str = "--psm 7",
    context: str | None = None,
    raise_on_error: bool = False,
) -> str:
    """Extract text from a PIL Image using tesseract OCR.

    Args:
        image: PIL Image to process.
        lang: Tesseract language code (default: Traditional Chinese).
        config: Tesseract page segmentation configuration.
        context: Optional safe identifier to include in OCR failure logs.

    Returns:
        Extracted text with whitespace stripped, or empty string on failure.
    """
    if not is_ocr_available():
        return ""

    try:
        return run_tesseract(image, lang=lang, config=config).strip()
    except Exception as exc:  # noqa: BLE001 -- OCR backends raise varied exceptions
        if raise_on_error:
            raise
        if context is None:
            logger.warning("OCR 辨識失敗", exc_info=True)
        else:
            logger.warning(
                "OCR 辨識失敗: %s error_type=%s",
                context,
                type(exc).__name__,
                exc_info=True,
            )
        return ""


class OcrFailure(StrEnum):
    UNAVAILABLE = "unavailable"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class PdfOcrResult:
    text: str
    failure: OcrFailure | None = None


def extract_text_from_pdf(
    pdf_path: PdfInput,
    *,
    lang: str = "chi_tra",
    resolution: int = 300,
) -> str:
    """OCR every page of a scanned PDF and return text in page order.

    Rendering and OCR errors are isolated to the current page. An unavailable
    tesseract installation or a PDF that cannot be opened produces an empty
    result so orchestration can decide whether to try another route.
    """
    return ocr_statement_pdf(pdf_path, lang=lang, resolution=resolution).text


def ocr_statement_pdf(
    pdf_path: PdfInput, *, lang: str = "chi_tra", resolution: int = 300
) -> PdfOcrResult:
    if not is_ocr_available():
        return PdfOcrResult("", OcrFailure.UNAVAILABLE)
    failed_pages = 0
    try:
        with open_statement_pages(pdf_path) as pages:
            page_texts: list[str] = []
            for page_number, page in enumerate(pages, start=1):
                try:
                    image = page.to_image(resolution=resolution).original
                    text = extract_text_from_image(
                        image, lang=lang, config="--psm 3", raise_on_error=True
                    )
                except Exception:  # noqa: BLE001 -- isolate one bad page
                    logger.warning(
                        "整頁 OCR 失敗: page=%d pdf=%s",
                        page_number,
                        pages.source_name,
                        exc_info=True,
                    )
                    failed_pages += 1
                    continue
                if text and text.strip():
                    page_texts.append(text.strip())
            return PdfOcrResult(
                "\n".join(page_texts),
                OcrFailure.FAILED if failed_pages and not page_texts else None,
            )
    except Exception:  # noqa: BLE001 -- malformed PDFs must reach orchestration
        logger.warning("整份 PDF OCR 失敗: pdf=%s", pdf_path.name, exc_info=True)
        return PdfOcrResult("", OcrFailure.FAILED)


def parse_ocr_text(text: str, bank_code: str) -> ParseResult | None:
    """Extract a conservative bill summary from OCR text.

    Bank-specific parsers remain the source of truth for detailed rows. This
    small adapter intentionally extracts only stable summary labels, allowing
    the ordered intake route to hand a scanned document to the next gate while
    leaving unsupported layouts for LLM or manual review. Returns ``None``
    unless billing month, amount due and due date are all present.
    """
    month = _first_match(
        text,
        (
            re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月"),
            re.compile(r"(\d{4})\s*[-/]\s*(\d{1,2})"),
            re.compile(r"(\d{3})\s*/\s*(\d{1,2})"),
        ),
    )
    billing_month = ""
    if month is not None:
        year, month_number = (int(month[0]), int(month[1]))
        if year < 1911:
            year += 1911
        if 1 <= month_number <= 12:
            billing_month = f"{year:04d}-{month_number:02d}"

    due_date = _extract_ocr_date(
        text,
        r"(?:繳費|繳款|付款)截止日[^\d]*(\d{3,4})\s*[/年-]\s*(\d{1,2})\s*[/月-]\s*(\d{1,2})",
    )
    total_match = re.search(
        r"(?:本期應繳(?:總額|總金額|金額)|應繳總額)[^\d-]*([\d,]+)", text
    )
    total_amount = int(total_match.group(1).replace(",", "")) if total_match else None

    # A candidate needs every summary field. A missing amount must never read
    # as a credit balance, and OCR may not omit the due date (ADR-0005); the
    # raw OCR text still reaches the LLM reference without a candidate.
    if not billing_month or due_date is None or total_amount is None:
        missing = [
            name
            for name, value in (
                ("billing_month", billing_month),
                ("due_date", due_date),
                ("total_amount", total_amount),
            )
            if value is None or value == ""
        ]
        logger.debug("OCR candidate missing summary fields: %s", ", ".join(missing))
        return None

    return ParseResult(
        bank_code=bank_code if bank_code.strip() else "",
        billing_month=billing_month,
        total_amount=total_amount,
        due_date=due_date,
        transactions=(),
    )


def _first_match(
    text: str, patterns: tuple[re.Pattern[str], ...]
) -> tuple[str, str] | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return match.group(1), match.group(2)
    return None


def _extract_ocr_date(text: str, pattern: str) -> date | None:
    match = re.search(pattern, text)
    if match is None:
        return None
    year, month, day = (int(match.group(i)) for i in range(1, 4))
    if year < 1911:
        year += 1911
    try:
        return date(year, month, day)
    except ValueError:
        return None
