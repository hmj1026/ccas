"""Shared fixtures for parser integration tests."""

from pathlib import Path

import pytest
from fpdf import FPDF

from ccas.parser.base import BankParser, PdfInput
from ccas.parser.pages import open_statement_pages
from ccas.parser.result import ParseResult

_CJK_FONT_CANDIDATES = [
    Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    Path("/System/Library/Fonts/STHeiti Medium.ttc"),
]


def _minimal_pdf_bytes() -> bytes:
    """Return a valid one-page PDF for fake parser-job fixtures."""
    pdf = FPDF()
    pdf.add_page()
    return bytes(pdf.output())


@pytest.fixture
def cjk_font_path() -> Path:
    """Resolve a CJK font path, skipping if none available."""
    for candidate in _CJK_FONT_CANDIDATES:
        if candidate.exists():
            return candidate
    pytest.skip("CJK font not available")


@pytest.fixture(autouse=True)
def staged_pdf_fixtures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give fake parser-job tests synthetic staged files for the read seam."""
    from ccas.config import get_settings
    from ccas.parser import intake

    staging_root = tmp_path / "staging"
    settings = get_settings()
    monkeypatch.setattr(settings, "staging_dir", str(staging_root))
    monkeypatch.setattr(intake, "get_settings", lambda: settings)

    names = {
        "bill",
        "cathay",
        "ctbc",
        "esun",
        "fubon",
        "sinopac",
        "taishin",
        "ubot",
        "unk",
        "unk-c",
        "unknown",
        *(f"u{number}" for number in range(25)),
    }
    pdf_bytes = _minimal_pdf_bytes()
    for name in names:
        path = staging_root / "tmp" / f"{name}.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pdf_bytes)

    test_path = staging_root / "test" / "bill.pdf"
    test_path.parent.mkdir(parents=True, exist_ok=True)
    test_path.write_bytes(pdf_bytes)


def can_parse_pdf(parser: BankParser, pdf_path: PdfInput) -> bool:
    """Run the public parser interface against adapter-backed PDF pages."""
    with open_statement_pages(pdf_path) as pages:
        return parser.can_parse(pages)


def parse_pdf(parser: BankParser, pdf_path: PdfInput) -> ParseResult:
    """Run the public parser interface against adapter-backed PDF pages."""
    with open_statement_pages(pdf_path) as pages:
        return parser.parse(pages)
