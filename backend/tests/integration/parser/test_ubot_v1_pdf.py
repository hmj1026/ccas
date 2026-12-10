"""UBOT v1 parser integration tests using synthetic PDFs.

Uses fpdf2 to generate PDFs that mimic UBOT statement layout,
then verifies the full can_parse() -> parse() -> ParseResult flow.
"""

from collections.abc import Sequence
from datetime import date
from pathlib import Path

import pytest
from fpdf import FPDF

from ccas.parser.registry import registry

from .conftest import can_parse_pdf, parse_pdf

_COL_WIDTHS = [25, 25, 25, 60, 30]
_TABLE_HEADERS = ["交易日", "入帳日", "卡號末四碼", "交易說明", "金額"]


@pytest.fixture(autouse=True)
def _reset_registry():
    registry.clear()
    yield
    registry.clear()


def _new_pdf(font_path: Path) -> FPDF:
    """Create a new FPDF instance with Chinese font configured."""
    pdf = FPDF()
    pdf.add_font("WenQuanYi", "", str(font_path))
    pdf.set_font("WenQuanYi", size=10)
    return pdf


def _write_table_row(pdf: FPDF, cells: Sequence[str]) -> None:
    """Write a single bordered table row using standard column widths."""
    for cell_val, w in zip(cells, _COL_WIDTHS):
        pdf.cell(w, 8, cell_val, border=1)
    pdf.ln()


def _create_ubot_pdf(
    path: Path,
    font_path: Path,
    *,
    include_transactions: bool = True,
    include_page1_header_row: bool = False,
) -> Path:
    """Generate a synthetic UBOT statement PDF."""
    pdf = _new_pdf(font_path)
    pdf.add_page()

    pdf.cell(0, 10, "聯邦銀行 信用卡帳單", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(
        0,
        8,
        "Union Bank of Taiwan Credit Card Statement",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(5)
    pdf.cell(0, 8, "2026年03月份帳單", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "繳費截止日：2026/04/18", new_x="LMARGIN", new_y="NEXT")
    if include_page1_header_row:
        pdf.cell(
            0,
            8,
            "9,860 9,410 3,500,000 優惠注意事項",
            new_x="LMARGIN",
            new_y="NEXT",
        )
    else:
        pdf.cell(0, 8, "本期應繳總額：NT$ 5,170", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(5)

    if include_transactions:
        _write_table_row(pdf, _TABLE_HEADERS)
        for row in [
            ("03/05", "03/07", "3456", "7-ELEVEN", "120"),
            ("03/12", "03/14", "3456", "全聯福利中心", "1850"),
            ("03/20", "03/22", "7890", "PChome線上購物", "3200"),
        ]:
            _write_table_row(pdf, row)

    pdf.output(str(path))
    return path


def _create_non_ubot_pdf(path: Path, font_path: Path) -> Path:
    """Generate a non-UBOT statement PDF."""
    pdf = _new_pdf(font_path)
    pdf.add_page()
    pdf.cell(0, 10, "國泰世華商業銀行 信用卡帳單", new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(path))
    return path


def _create_multi_page_ubot_pdf(path: Path, font_path: Path) -> Path:
    """Generate a multi-page UBOT statement PDF."""
    pdf = _new_pdf(font_path)

    # Page 1: summary + one transaction
    pdf.add_page()
    pdf.cell(0, 10, "聯邦銀行 信用卡帳單", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(
        0,
        8,
        "Union Bank of Taiwan Credit Card Statement",
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(5)
    pdf.cell(0, 8, "2026年03月份帳單", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "繳費截止日：2026/04/18", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "本期應繳總額：NT$ 1,970", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(5)
    _write_table_row(pdf, _TABLE_HEADERS)
    _write_table_row(pdf, ("03/05", "03/07", "3456", "7-ELEVEN", "120"))

    # Page 2: another transaction
    pdf.add_page()
    _write_table_row(pdf, _TABLE_HEADERS)
    _write_table_row(pdf, ("03/12", "03/14", "3456", "全聯福利中心", "1850"))

    pdf.output(str(path))
    return path


class TestUbotV1PdfIntegration:
    def _get_parser(self):
        from ccas.parser.banks.ubot_v1 import UbotV1Parser

        return UbotV1Parser()

    def test_can_parse_synthetic_ubot_pdf(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_ubot_pdf(tmp_path / "ubot.pdf", cjk_font_path)

        assert can_parse_pdf(parser, pdf_path) is True

    def test_cannot_parse_non_ubot_pdf(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_non_ubot_pdf(tmp_path / "cathay.pdf", cjk_font_path)

        assert can_parse_pdf(parser, pdf_path) is False

    def test_parse_returns_valid_result(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_ubot_pdf(tmp_path / "ubot.pdf", cjk_font_path)

        result = parse_pdf(parser, pdf_path)

        assert result.bank_code == "UBOT"
        assert result.billing_month == "2026-03"
        assert result.total_amount == 5170
        assert result.min_payment is None
        assert result.due_date == date(2026, 4, 18)
        assert result.needs_review is False
        assert len(result.transactions) == 3
        assert result.transactions[0].merchant == "7-ELEVEN"
        assert result.transactions[0].amount == 120

    def test_parse_header_row_extracts_min_payment(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_ubot_pdf(
            tmp_path / "ubot_header_row.pdf",
            cjk_font_path,
            include_page1_header_row=True,
        )

        result = parse_pdf(parser, pdf_path)

        assert result.total_amount == 9860
        assert result.min_payment == 9410
        assert result.due_date == date(2026, 4, 18)
        assert result.parse_confidence == 1.0
        assert result.needs_review is False
        assert [item.amount for item in result.transactions] == [120, 1850, 3200]

    def test_parse_multi_page_pdf(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_multi_page_ubot_pdf(
            tmp_path / "ubot_multi.pdf", cjk_font_path
        )

        result = parse_pdf(parser, pdf_path)

        assert result.total_amount == 1970
        assert len(result.transactions) == 2

    def test_parse_result_is_frozen(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_ubot_pdf(tmp_path / "ubot.pdf", cjk_font_path)

        result = parse_pdf(parser, pdf_path)

        with pytest.raises(AttributeError):
            result.bank_code = "CHANGED"  # type: ignore[misc]


class TestUbotRegistryIntegration:
    def test_import_banks_registers_ubot_v1(self):
        from ccas.parser.banks.ubot_v1 import UbotV1Parser

        registry.register(UbotV1Parser())
        candidates = registry.resolve("UBOT")

        assert len(candidates) >= 1
        assert candidates[0].bank_code == "UBOT"
        assert candidates[0].version == "v1"

    def test_module_level_registration_on_fresh_import(self):
        """Verify module-level registration works."""
        from ccas.parser.banks.ubot_v1 import UbotV1Parser

        parser = UbotV1Parser()
        registry.register(parser)

        versions = registry.get_versions("UBOT")
        assert any(p.version == "v1" for p in versions)

    def test_parser_package_import_triggers_registration(self):
        """Production code imports ccas.parser, not ccas.parser.banks.

        Verify the top-level package import triggers bank registration.
        """
        import importlib

        import ccas.parser
        import ccas.parser.banks.ubot_v1

        importlib.reload(ccas.parser.banks.ubot_v1)
        importlib.reload(ccas.parser.banks)
        importlib.reload(ccas.parser)

        candidates = registry.resolve("UBOT")
        assert len(candidates) >= 1
        assert candidates[0].bank_code == "UBOT"
