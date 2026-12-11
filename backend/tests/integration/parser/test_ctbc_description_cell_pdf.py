"""CTBC description-cell OCR against a real (fpdf2-generated) PDF.

Only the image-to-text function is stubbed; page search, word extraction,
rendering and cropping run for real so the crop boxes can be checked against
the words actually present in the PDF.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from fpdf import FPDF

from ccas.parser.banks import ctbc_v1
from ccas.parser.pages import open_statement_pages
from ccas.parser.registry import registry

from .conftest import parse_pdf

_GAP_WIDTHS = [60, 90, 40]
_AMOUNTS = ["91", "52", "52"]
_POSTING_DATES = ["116/02/06", "116/02/07", "116/02/07"]
_TRANS_DATES = ["116/02/04", "116/02/05", "116/02/05"]


@pytest.fixture(autouse=True)
def _reset_registry():
    registry.clear()
    yield
    registry.clear()


def _create_pdf_with_empty_description_rows(path: Path, font_path: Path) -> Path:
    pdf = FPDF()
    pdf.add_font("WenQuanYi", "", str(font_path))
    pdf.set_font("WenQuanYi", size=10)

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
    ]:
        pdf.cell(0, 8, line, new_x="LMARGIN", new_y="NEXT")
    # The description column is left out, as when CJK glyphs have no
    # Unicode mapping; the gap width differs per row.
    for trans, posting, gap, amount in zip(
        _TRANS_DATES, _POSTING_DATES, _GAP_WIDTHS, _AMOUNTS, strict=True
    ):
        pdf.cell(30, 8, trans)
        pdf.cell(30, 8, posting)
        pdf.cell(gap, 8, "")
        pdf.cell(15, 8, amount)
        pdf.cell(15, 8, "0000")
        pdf.cell(10, 8, "TW", new_x="LMARGIN", new_y="NEXT")

    pdf.add_page()
    pdf.cell(0, 8, "$4,870( ) $1,200( )", new_x="LMARGIN", new_y="NEXT")

    pdf.output(str(path))
    return path


def test_crop_boxes_lie_between_second_date_and_amount_on_distinct_rows(
    tmp_path, cjk_font_path
):
    pdf_path = _create_pdf_with_empty_description_rows(
        tmp_path / "ctbc_empty_description.pdf", cjk_font_path
    )
    recorded_boxes: list[dict[str, float]] = []
    real_bbox = ctbc_v1._description_cell_bbox

    def recording_bbox(*args, **kwargs):
        bbox = real_bbox(*args, **kwargs)
        assert bbox is not None
        recorded_boxes.append(bbox)
        return bbox

    with (
        patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
        patch(
            "ccas.parser.banks.ctbc_v1.extract_text_from_image",
            side_effect=["First", "Second", "Third"],
        ) as ocr_text,
        patch(
            "ccas.parser.banks.ctbc_v1._description_cell_bbox",
            side_effect=recording_bbox,
        ),
    ):
        result = parse_pdf(ctbc_v1.CtbcV1Parser(), pdf_path)

    assert [item.merchant for item in result.transactions] == [
        "First",
        "Second",
        "Third",
    ]
    assert [item.amount for item in result.transactions] == [91, 52, 52]
    assert ocr_text.call_count == 3
    assert len(recorded_boxes) == 3

    with open_statement_pages(pdf_path) as pages:
        words = pages[1].words()
    for index, box in enumerate(recorded_boxes):
        posting = next(
            w
            for w in words
            if w["text"] == _POSTING_DATES[index]
            and w["top"] <= box["bottom"]
            and w["bottom"] >= box["top"]
        )
        amount = next(
            w
            for w in words
            if w["text"] == _AMOUNTS[index]
            and w["top"] <= box["bottom"]
            and w["bottom"] >= box["top"]
        )
        assert box["x0"] == pytest.approx(float(posting["x1"]))
        assert box["x1"] == pytest.approx(float(amount["x0"]))
        assert box["x0"] < box["x1"]
    assert recorded_boxes[0]["bottom"] <= recorded_boxes[1]["top"] + 1e-6
    assert recorded_boxes[1]["bottom"] <= recorded_boxes[2]["top"] + 1e-6
    # Rows 2 and 3 share dates and amount but have different gaps.
    assert recorded_boxes[1]["x1"] != pytest.approx(recorded_boxes[2]["x1"])
