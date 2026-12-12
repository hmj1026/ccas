"""CTBC merchant descriptions read from the embedded bitmap (issue #250).

Each CTBC merchant description is an embedded 1-bit image. These tests build
synthetic bitmaps in code and fake tesseract, then assert on the public parse
result. No image or text from a real statement is used.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

from PIL import Image, ImageChops, ImageDraw

from ccas.parser.banks.ctbc.merchant_bitmap import (
    DashResolution,
    find_isolated_bars,
    resolve_dashes,
    trim_extra_trailing_latin,
)
from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
from ccas.parser.ocr import OcrBox
from ccas.parser.result import ParseResult

from .conftest import CTBC_ROC_FIRST_PAGE_TEXT, make_mock_page, make_statement_pages

_PLACEHOLDER = "商家名稱無法辨識"
_ROW_LINES = (
    "115/02/09 115/02/11 28 6713 TW",
    "115/02/12 115/02/23 75 6713 TW",
    "115/02/15 115/02/23 228 6713 TW",
)


def _bitmap(
    *boxes: tuple[int, int, int, int], size: tuple[int, int] = (60, 20)
) -> Image.Image:
    """A white "L" bitmap with black filled rectangles (x0, y0, x1, y1 inclusive)."""
    image = Image.new("L", size, 255)
    draw = ImageDraw.Draw(image)
    for box in boxes:
        draw.rectangle(box, fill=0)
    return image


def _page_with_bitmaps(*bitmaps: Image.Image | None) -> MagicMock:
    """One CTBC page with one image-only transaction row per bitmap."""
    rows = _ROW_LINES[: len(bitmaps)]
    page = make_mock_page(CTBC_ROC_FIRST_PAGE_TEXT + "\n" + "\n".join(rows))
    images: list[dict[str, Any]] = []
    positions: list[dict[str, float]] = []
    for index, bitmap in enumerate(bitmaps):
        top = 100.0 + 20.0 * index
        images.append(
            {
                "x0": 125.0,
                "x1": 165.0,
                "width": 40.0,
                "top": top,
                "bottom": top + 10.0,
                "test_bitmap": bitmap,
            }
        )
        positions.append({"top": top, "bottom": top + 12.0})
    page.images = images
    page.search.return_value = positions
    return page


@contextmanager
def _fake_ocr(reader: Callable[[Any], str]) -> Iterator[MagicMock]:
    """Make tesseract available, serve bitmaps from the fixture, fake the reading."""
    with (
        patch("ccas.parser.banks.ctbc_v1.is_ocr_available", return_value=True),
        patch(
            "ccas.parser.banks.ctbc_v1.image_mask_bitmap",
            side_effect=lambda image: image.get("test_bitmap"),
        ),
        patch(
            "ccas.parser.banks.ctbc_v1.extract_text_from_image",
            side_effect=lambda image, *args, **kwargs: reader(image),
        ) as ocr,
    ):
        yield ocr


def _parse(page: MagicMock) -> ParseResult:
    return CtbcV1Parser().parse(make_statement_pages(page))


def _is_pil(image: Any) -> bool:
    return isinstance(image, Image.Image)


def _same_pixels(left: Image.Image, right: Image.Image) -> bool:
    return (
        left.size == right.size and ImageChops.difference(left, right).getbbox() is None
    )


class TestEmbeddedBitmapRecognition:
    def test_reads_the_bitmap_with_a_white_border_instead_of_the_page_render(self):
        bitmap = _bitmap((5, 4, 20, 15), (30, 4, 50, 15))
        page = _page_with_bitmaps(bitmap)

        with _fake_ocr(
            lambda image: "MERCHANT ALPHA" if _is_pil(image) else "RENDER"
        ) as ocr:
            result = _parse(page)

        assert [item.merchant for item in result.transactions] == ["MERCHANT ALPHA"]
        page.crop.assert_not_called()
        (call,) = ocr.call_args_list
        read = call.args[0]
        assert read.size == (bitmap.width + 20, bitmap.height + 20)
        assert _same_pixels(read.convert("L").crop((10, 10, 70, 30)), bitmap)
        # Whiten the interior; what is left is the border, which must be white.
        interior = Image.new("L", read.size, 0)
        interior.paste(Image.new("L", bitmap.size, 255), (10, 10))
        assert _same_pixels(
            ImageChops.lighter(read.convert("L"), interior),
            Image.new("L", read.size, 255),
        )

    def test_rows_sharing_a_byte_identical_bitmap_get_one_reading(self):
        first = _bitmap((5, 4, 20, 15))
        second = _bitmap((5, 4, 20, 15))
        other = _bitmap((5, 4, 40, 15))
        page = _page_with_bitmaps(first, other, second)
        readings = iter(["SHOP ONE", "SHOP TWO", "SHOP ONE AGAIN"])

        with _fake_ocr(lambda image: next(readings)) as ocr:
            result = _parse(page)

        assert [item.merchant for item in result.transactions] == [
            "SHOP ONE",
            "SHOP TWO",
            "SHOP ONE",
        ]
        assert ocr.call_count == 2

    def test_empty_bordered_reading_falls_back_to_the_unpadded_bitmap(self):
        bitmap = _bitmap((5, 4, 20, 15))
        page = _page_with_bitmaps(bitmap)

        def reader(image: Any) -> str:
            if _is_pil(image) and image.size == bitmap.size:
                return "UNPADDED SHOP"
            return ""

        with _fake_ocr(reader) as ocr:
            result = _parse(page)

        assert result.transactions[0].merchant == "UNPADDED SHOP"
        assert [call.args[0].size for call in ocr.call_args_list] == [
            (80, 40),
            (60, 20),
        ]
        page.crop.assert_not_called()

    def test_empty_bitmap_readings_fall_back_to_the_page_render(self):
        page = _page_with_bitmaps(_bitmap((5, 4, 20, 15)))

        with _fake_ocr(lambda image: "" if _is_pil(image) else "RENDERED SHOP") as ocr:
            result = _parse(page)

        assert result.transactions[0].merchant == "RENDERED SHOP"
        assert ocr.call_count == 3
        page.crop.assert_called_once_with((125.0, 100.0, 165.0, 110.0))

    def test_unreadable_shared_bitmap_is_read_once_and_each_row_keeps_its_render(self):
        page = _page_with_bitmaps(_bitmap((5, 4, 20, 15)), _bitmap((5, 4, 20, 15)))
        renders = iter(["", "SECOND ROW RENDER"])

        with _fake_ocr(lambda image: "" if _is_pil(image) else next(renders)) as ocr:
            result = _parse(page)

        assert [item.merchant for item in result.transactions] == [
            _PLACEHOLDER,
            "SECOND ROW RENDER",
        ]
        bitmap_reads = [call for call in ocr.call_args_list if _is_pil(call.args[0])]
        assert len(bitmap_reads) == 2
        assert page.crop.call_count == 2

    def test_image_without_a_decodable_bitmap_keeps_the_page_render(self):
        page = _page_with_bitmaps(None)

        with _fake_ocr(lambda image: "RENDERED SHOP") as ocr:
            result = _parse(page)

        assert result.transactions[0].merchant == "RENDERED SHOP"
        assert ocr.call_count == 1
        page.crop.assert_called_once_with((125.0, 100.0, 165.0, 110.0))

    def test_unavailable_ocr_reads_nothing_and_keeps_the_placeholder(self):
        page = _page_with_bitmaps(_bitmap((5, 4, 20, 15)))

        with (
            patch(
                "ccas.parser.banks.ctbc_v1.image_mask_bitmap",
                side_effect=lambda image: image.get("test_bitmap"),
            ),
            patch("ccas.parser.banks.ctbc_v1.extract_text_from_image") as ocr,
        ):
            result = _parse(page)

        assert result.transactions[0].merchant == _PLACEHOLDER
        ocr.assert_not_called()


# Bar geometry of the CTBC bitmap font at its native size, as measured on the
# local statements: the full-width dash is 24 x 3 px, the numeral 一 30 x 2 px.
_PARTS = {
    "glyph": (20, 5, 20),  # width, top row, height: stands in for any glyph
    "dash": (24, 14, 3),
    "yi": (30, 14, 2),
    "long": (34, 14, 2),  # a bar of neither length
}


def _glyph_row(*parts: str, gap: int = 6) -> Image.Image:
    """Lay out parts left to right; "+" before a part glues it to the previous one."""
    image = Image.new("L", (400, 36), 255)
    draw = ImageDraw.Draw(image)
    x = 2
    for part in parts:
        glued = part.startswith("+")
        name = part.lstrip("+")
        width, top, height = _PARTS[name]
        if not glued and x > 2:
            x += gap
        draw.rectangle((x, top, x + width - 1, top + height - 1), fill=0)
        x += width
    return image.crop((0, 0, x + 2, 36))


class TestDashGeometry:
    def test_short_bar_between_glyphs_is_a_full_width_dash(self):
        bitmap = _glyph_row("glyph", "dash", "glyph")

        resolution = resolve_dashes("甲一乙", bitmap)

        assert resolution == DashResolution("甲－乙", ambiguous=False)

    def test_long_bar_stays_the_numeral_one(self):
        bitmap = _glyph_row("glyph", "yi", "glyph")

        assert resolve_dashes("甲一乙", bitmap) == DashResolution("甲一乙", False)

    def test_each_bar_decides_its_own_token_in_order(self):
        bitmap = _glyph_row("glyph", "yi", "glyph", "dash", "glyph")

        assert resolve_dashes("統一店一號", bitmap).text == "統一店－號"

    def test_bar_touching_a_glyph_leaves_the_text_ambiguous(self):
        bitmap = _glyph_row("glyph", "+dash", "glyph")

        assert resolve_dashes("甲一乙", bitmap) == DashResolution("甲一乙", True)

    def test_token_and_bar_counts_that_differ_are_ambiguous(self):
        bitmap = _glyph_row("glyph", "dash", "glyph", "dash", "glyph")

        assert resolve_dashes("甲一乙丙", bitmap) == DashResolution("甲一乙丙", True)

    def test_bar_of_neither_length_is_not_counted(self):
        bitmap = _glyph_row("glyph", "long", "glyph")

        assert resolve_dashes("甲一乙", bitmap) == DashResolution("甲一乙", True)

    def test_bar_of_neither_length_beside_a_dash_leaves_the_text_ambiguous(self):
        bitmap = _glyph_row("glyph", "long", "glyph", "dash", "glyph")

        assert resolve_dashes("甲乙一丙", bitmap) == DashResolution("甲乙一丙", True)

    def test_numeral_between_ascii_is_left_to_the_hyphen_rule(self):
        bitmap = _glyph_row("glyph", "dash", "glyph")

        assert resolve_dashes("A一B", bitmap) == DashResolution("A一B", False)

    def test_text_without_the_numeral_is_untouched(self):
        bitmap = _glyph_row("glyph", "dash", "glyph")

        assert resolve_dashes("甲乙", bitmap) == DashResolution("甲乙", False)

    def test_bars_are_found_with_length_and_thickness(self):
        bitmap = _glyph_row("glyph", "dash", "glyph", "yi")

        bars = find_isolated_bars(bitmap)

        assert [(bar.length, bar.thickness) for bar in bars] == [(24, 3), (30, 2)]


class TestDashRuleInParse:
    def test_bitmap_reading_gets_the_dash_its_bar_shows(self):
        page = _page_with_bitmaps(_glyph_row("glyph", "dash", "glyph"))

        with _fake_ocr(lambda image: "甲一乙"):
            result = _parse(page)

        assert result.transactions[0].merchant == "甲－乙"

    def test_render_reading_without_a_bitmap_is_unchanged(self):
        page = _page_with_bitmaps(None)

        with _fake_ocr(lambda image: "甲一乙"):
            result = _parse(page)

        assert result.transactions[0].merchant == "甲一乙"


def _latin_row(letters: int) -> Image.Image:
    """A 20 px glyph block followed by ``letters`` 8 px blobs, 4 px apart."""
    image = Image.new("L", (24 + 12 * letters + 2, 36), 255)
    draw = ImageDraw.Draw(image)
    draw.rectangle((2, 5, 21, 24), fill=0)
    for index in range(letters):
        x = 26 + 12 * index
        draw.rectangle((x, 10, x + 7, 24), fill=0)
    return image


def _latin_boxes(text_letters: str, *, offset: int = 0) -> list[OcrBox]:
    """Boxes for one glyph and the given letters, one 8 px box per blob slot."""
    boxes = [OcrBox("甲", 2 + offset, 22 + offset)]
    for index, char in enumerate(text_letters):
        x = 26 + 12 * index + offset
        boxes.append(OcrBox(char, x, x + 8))
    return boxes


class TestTrailingLatinLetter:
    def test_one_letter_more_than_the_blobs_drops_the_last_letter(self):
        image = _latin_row(2)
        boxes = _latin_boxes("ABC")
        boxes[-1] = OcrBox("C", 36, image.width - 1)  # overlaps the second blob

        assert trim_extra_trailing_latin("甲ABC", boxes, image) == "甲AB"

    def test_letters_one_pixel_apart_are_not_taken_for_one_letter(self):
        image = Image.new("L", (60, 36), 255)
        draw = ImageDraw.Draw(image)
        draw.rectangle((2, 5, 21, 24), fill=0)
        for x in (26, 38, 47):  # the last two blobs are 1 px apart
            draw.rectangle((x, 10, x + 7, 24), fill=0)
        boxes = [
            OcrBox("甲", 2, 22),
            OcrBox("A", 26, 34),
            OcrBox("B", 38, 46),
            OcrBox("C", 47, 55),
        ]

        assert trim_extra_trailing_latin("甲ABC", boxes, image) == "甲ABC"

    def test_letters_matching_the_blobs_are_kept(self):
        image = _latin_row(3)

        assert trim_extra_trailing_latin("甲ABC", _latin_boxes("ABC"), image) == "甲ABC"

    def test_a_space_before_the_dropped_letter_goes_with_it(self):
        image = _latin_row(2)
        boxes = _latin_boxes("AB") + [OcrBox("C", 38, image.width - 1)]

        assert trim_extra_trailing_latin("甲AB C", boxes, image) == "甲AB"

    def test_two_letters_more_than_the_blobs_is_left_alone(self):
        image = _latin_row(1)
        boxes = _latin_boxes("A") + [OcrBox("B", 26, 34), OcrBox("C", 28, 34)]

        assert trim_extra_trailing_latin("甲ABC", boxes, image) == "甲ABC"

    def test_boxes_that_disagree_with_the_text_are_left_alone(self):
        image = _latin_row(2)

        assert trim_extra_trailing_latin("甲ABC", _latin_boxes("AB"), image) == "甲ABC"

    def test_text_without_a_trailing_latin_run_after_other_script_is_untouched(self):
        image = _latin_row(2)

        assert trim_extra_trailing_latin("ABC", _latin_boxes("ABC"), image) == "ABC"
        assert trim_extra_trailing_latin("甲乙", _latin_boxes(""), image) == "甲乙"

    def test_misplaced_letter_box_does_not_hide_a_printed_letter(self):
        # Tesseract stacked the first two letter boxes on the second blob, so
        # the boxes cover two blobs; the ink after the glyph still shows three.
        image = _latin_row(3)
        boxes = [
            OcrBox("甲", 2, 22),
            OcrBox("A", 38, 39),
            OcrBox("B", 38, 46),
            OcrBox("C", 50, 58),
        ]

        assert trim_extra_trailing_latin("甲ABC", boxes, image) == "甲ABC"

    def test_glyph_box_ending_inside_ink_is_left_alone(self):
        image = _latin_row(2)
        boxes = [OcrBox("甲", 2, 28)] + _latin_boxes("ABC")[1:]
        boxes[-1] = OcrBox("C", 36, image.width - 1)

        assert trim_extra_trailing_latin("甲ABC", boxes, image) == "甲ABC"

    def test_no_boxes_is_left_alone(self):
        assert trim_extra_trailing_latin("甲ABC", [], _latin_row(2)) == "甲ABC"


class TestTrailingLatinInParse:
    def test_bitmap_reading_loses_a_letter_the_bitmap_does_not_have(self):
        bitmap = _latin_row(2)
        page = _page_with_bitmaps(bitmap)
        # Boxes are in the coordinates of the bordered image tesseract read.
        boxes = _latin_boxes("AB", offset=10) + [OcrBox("C", 46, bitmap.width + 9)]

        with (
            _fake_ocr(lambda image: "甲ABC"),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_boxes_from_image",
                return_value=boxes,
            ) as box_reader,
        ):
            result = _parse(page)

        assert result.transactions[0].merchant == "甲AB"
        (call,) = box_reader.call_args_list
        assert call.args[0].size == (bitmap.width + 20, bitmap.height + 20)

    def test_render_reading_is_not_checked(self):
        page = _page_with_bitmaps(None)

        with (
            _fake_ocr(lambda image: "甲ABC"),
            patch("ccas.parser.banks.ctbc_v1.extract_boxes_from_image") as box_reader,
        ):
            result = _parse(page)

        assert result.transactions[0].merchant == "甲ABC"
        box_reader.assert_not_called()

    def test_reading_without_a_trailing_latin_run_reads_no_boxes(self):
        page = _page_with_bitmaps(_latin_row(2))

        with (
            _fake_ocr(lambda image: "甲乙"),
            patch("ccas.parser.banks.ctbc_v1.extract_boxes_from_image") as box_reader,
        ):
            _parse(page)

        box_reader.assert_not_called()
