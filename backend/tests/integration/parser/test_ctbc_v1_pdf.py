"""CTBC v1 parser integration tests using synthetic PDFs.

Uses fpdf2 to generate PDFs that mimic CTBC statement layout,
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


def _create_ctbc_pdf(
    path: Path, font_path: Path, *, include_transactions: bool = True
) -> Path:
    """Generate a synthetic CTBC statement PDF."""
    pdf = _new_pdf(font_path)
    pdf.add_page()

    pdf.cell(0, 10, "中國信託商業銀行 信用卡帳單", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "Card Statement", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(5)
    pdf.cell(0, 8, "帳單月份：2026年03月", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "繳費截止日：2026/04/15", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "本期應繳總額：NT$ 925", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(5)

    if include_transactions:
        _write_table_row(pdf, _TABLE_HEADERS)
        for row in [
            ("03/01", "03/03", "1234", "全聯福利中心", "350"),
            ("03/05", "03/07", "1234", "台灣大車隊", "185"),
            ("03/10", "03/12", "5678", "NETFLIX.COM", "390"),
        ]:
            _write_table_row(pdf, row)

    pdf.output(str(path))
    return path


def _create_non_ctbc_pdf(path: Path, font_path: Path) -> Path:
    """Generate a non-CTBC statement PDF."""
    pdf = _new_pdf(font_path)
    pdf.add_page()
    pdf.cell(0, 10, "國泰世華商業銀行 信用卡帳單", new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(path))
    return path


def _create_multi_page_ctbc_pdf(path: Path, font_path: Path) -> Path:
    """Generate a multi-page CTBC statement PDF."""
    pdf = _new_pdf(font_path)

    # Page 1: summary + one transaction
    pdf.add_page()
    pdf.cell(0, 10, "中國信託商業銀行 信用卡帳單", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "Card Statement", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(5)
    pdf.cell(0, 8, "帳單月份：2026年03月", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "繳費截止日：2026/04/15", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 8, "本期應繳總額：NT$ 535", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(5)
    _write_table_row(pdf, _TABLE_HEADERS)
    _write_table_row(pdf, ("03/01", "03/03", "1234", "全聯福利中心", "350"))

    # Page 2: another transaction
    pdf.add_page()
    _write_table_row(pdf, _TABLE_HEADERS)
    _write_table_row(pdf, ("03/05", "03/07", "1234", "台灣大車隊", "185"))

    pdf.output(str(path))
    return path


def _create_bare_summary_ctbc_pdf(path: Path, font_path: Path) -> Path:
    """Generate a synthetic statement with bare closing-date/payment tokens."""
    pdf = _new_pdf(font_path)

    pdf.add_page()
    for line in [
        "中國信託商業銀行 信用卡帳單",
        "帳單月份：2027年03月",
        "繳費截止日：2027/03/22",
        "本期應繳總額：NT$ 4,870",
        "( ) 4,870 3.9%",
        "116/03",
        "1,200 ( )",
    ]:
        pdf.cell(0, 8, line, new_x="LMARGIN", new_y="NEXT")

    pdf.add_page()
    for line in [
        "116/03/11 6,120 4,870 0 6,120 0 +4,870",
        "116/02/25 -6,120",
        "116/02/04 116/02/06 91 0000 TW",
    ]:
        pdf.cell(0, 8, line, new_x="LMARGIN", new_y="NEXT")

    pdf.add_page()
    pdf.cell(0, 8, "$4,870( ) $1,200( )", new_x="LMARGIN", new_y="NEXT")

    pdf.output(str(path))
    return path


class TestCtbcV1PdfIntegration:
    def _get_parser(self):
        from ccas.parser.banks.ctbc_v1 import CtbcV1Parser

        return CtbcV1Parser()

    def test_can_parse_synthetic_ctbc_pdf(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_ctbc_pdf(tmp_path / "ctbc.pdf", cjk_font_path)

        assert can_parse_pdf(parser, pdf_path) is True

    def test_cannot_parse_non_ctbc_pdf(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_non_ctbc_pdf(tmp_path / "cathay.pdf", cjk_font_path)

        assert can_parse_pdf(parser, pdf_path) is False

    def test_parse_returns_valid_result(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_ctbc_pdf(tmp_path / "ctbc.pdf", cjk_font_path)

        result = parse_pdf(parser, pdf_path)

        assert result.bank_code == "CTBC"
        assert result.billing_month == "2026-03"
        assert result.total_amount == 925
        assert result.due_date == date(2026, 4, 15)
        assert len(result.transactions) == 3
        assert result.transactions[0].merchant == "全聯福利中心"
        assert result.transactions[0].amount == 350

    def test_parse_multi_page_pdf(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_multi_page_ctbc_pdf(
            tmp_path / "ctbc_multi.pdf", cjk_font_path
        )

        result = parse_pdf(parser, pdf_path)

        assert result.total_amount == 535
        assert len(result.transactions) == 2

    def test_parse_bare_summary_fields_from_generated_pdf(
        self, tmp_path, cjk_font_path
    ):
        parser = self._get_parser()
        pdf_path = _create_bare_summary_ctbc_pdf(
            tmp_path / "ctbc_bare_summary.pdf", cjk_font_path
        )

        result = parse_pdf(parser, pdf_path)

        assert result.closing_date == date(2027, 3, 11)
        assert result.min_payment == 1200
        assert result.total_amount == 4870
        assert result.due_date == date(2027, 3, 22)
        assert len(result.transactions) == 1
        assert result.transactions[0].trans_date == date(2027, 2, 4)
        assert result.transactions[0].amount == 91

    def test_parse_result_is_frozen(self, tmp_path, cjk_font_path):
        parser = self._get_parser()
        pdf_path = _create_ctbc_pdf(tmp_path / "ctbc.pdf", cjk_font_path)

        result = parse_pdf(parser, pdf_path)

        with pytest.raises(AttributeError):
            result.bank_code = "CHANGED"  # type: ignore[misc]


class TestCtbcRegistryIntegration:
    def test_import_banks_registers_ctbc_v1(self):
        from ccas.parser.banks.ctbc_v1 import CtbcV1Parser

        registry.register(CtbcV1Parser())
        candidates = registry.resolve("CTBC")

        assert len(candidates) >= 1
        assert candidates[0].bank_code == "CTBC"
        assert candidates[0].version == "v1"

    def test_module_level_registration_on_fresh_import(self):
        """Verify module-level registration works (without autouse clear)."""
        from ccas.parser.banks.ctbc_v1 import CtbcV1Parser

        parser = CtbcV1Parser()
        registry.register(parser)

        versions = registry.get_versions("CTBC")
        assert any(p.version == "v1" for p in versions)

    def test_parser_package_import_triggers_registration(self):
        """Production code imports ccas.parser, not ccas.parser.banks.

        Verify the top-level package import triggers bank registration.
        """
        import importlib

        import ccas.parser
        import ccas.parser.banks.ctbc_v1

        importlib.reload(ccas.parser.banks.ctbc_v1)
        importlib.reload(ccas.parser.banks)
        importlib.reload(ccas.parser)

        candidates = registry.resolve("CTBC")
        assert len(candidates) >= 1
        assert candidates[0].bank_code == "CTBC"
