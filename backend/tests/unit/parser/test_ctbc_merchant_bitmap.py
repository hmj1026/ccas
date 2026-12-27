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
    def test_reads_bitmap_with_white_border_and_deduplicates_identical_bitmaps(self):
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

        # Identical bitmaps across rows are read once.
        first = _bitmap((5, 4, 20, 15))
        second = _bitmap((5, 4, 20, 15))
        other = _bitmap((5, 4, 40, 15))
        dedup_page = _page_with_bitmaps(first, other, second)
        readings = iter(["SHOP ONE", "SHOP TWO", "SHOP ONE AGAIN"])

        with _fake_ocr(lambda image: next(readings)) as dedup_ocr:
            dedup_result = _parse(dedup_page)

        assert [item.merchant for item in dedup_result.transactions] == [
            "SHOP ONE",
            "SHOP TWO",
            "SHOP ONE",
        ]
        assert dedup_ocr.call_count == 2

    def test_empty_bitmap_readings_fall_back_to_unpadded_then_page_render(self):
        bitmap = _bitmap((5, 4, 20, 15))
        unpadded_page = _page_with_bitmaps(bitmap)

        def reader(image: Any) -> str:
            if _is_pil(image) and image.size == bitmap.size:
                return "UNPADDED SHOP"
            return ""

        with _fake_ocr(reader) as ocr:
            unpadded_result = _parse(unpadded_page)

        assert unpadded_result.transactions[0].merchant == "UNPADDED SHOP"
        assert [call.args[0].size for call in ocr.call_args_list] == [
            (80, 40),
            (60, 20),
        ]
        unpadded_page.crop.assert_not_called()

        render_page = _page_with_bitmaps(_bitmap((5, 4, 20, 15)))
        with _fake_ocr(
            lambda image: "" if _is_pil(image) else "RENDERED SHOP"
        ) as render_ocr:
            render_result = _parse(render_page)

        assert render_result.transactions[0].merchant == "RENDERED SHOP"
        assert render_ocr.call_count == 3
        render_page.crop.assert_called_once_with((125.0, 100.0, 165.0, 110.0))

    def test_unreadable_shared_bitmap_and_missing_bitmap_keep_row_renders(self):
        shared_page = _page_with_bitmaps(
            _bitmap((5, 4, 20, 15)), _bitmap((5, 4, 20, 15))
        )
        renders = iter(["", "SECOND ROW RENDER"])

        with _fake_ocr(
            lambda image: "" if _is_pil(image) else next(renders)
        ) as shared_ocr:
            shared_result = _parse(shared_page)

        assert [item.merchant for item in shared_result.transactions] == [
            _PLACEHOLDER,
            "SECOND ROW RENDER",
        ]
        bitmap_reads = [
            call for call in shared_ocr.call_args_list if _is_pil(call.args[0])
        ]
        assert len(bitmap_reads) == 2
        assert shared_page.crop.call_count == 2

        missing_page = _page_with_bitmaps(None)
        with _fake_ocr(lambda image: "RENDERED SHOP") as missing_ocr:
            missing_result = _parse(missing_page)

        assert missing_result.transactions[0].merchant == "RENDERED SHOP"
        assert missing_ocr.call_count == 1
        missing_page.crop.assert_called_once_with((125.0, 100.0, 165.0, 110.0))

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
    def test_resolve_dashes_across_bar_geometries_and_ambiguity_rules(self):
        cases = [
            (
                "short-bar-is-dash",
                "甲一乙",
                ("glyph", "dash", "glyph"),
                DashResolution("甲－乙", ambiguous=False),
            ),
            (
                "long-bar-stays-yi",
                "甲一乙",
                ("glyph", "yi", "glyph"),
                DashResolution("甲一乙", ambiguous=False),
            ),
            (
                "multiple-bars-in-order",
                "統一店一號",
                ("glyph", "yi", "glyph", "dash", "glyph"),
                DashResolution("統一店－號", ambiguous=False),
            ),
            (
                "touching-glyph-ambiguous",
                "甲一乙",
                ("glyph", "+dash", "glyph"),
                DashResolution("甲一乙", ambiguous=True),
            ),
            (
                "count-mismatch-ambiguous",
                "甲一乙丙",
                ("glyph", "dash", "glyph", "dash", "glyph"),
                DashResolution("甲一乙丙", ambiguous=True),
            ),
            (
                "unknown-length-not-counted",
                "甲一乙",
                ("glyph", "long", "glyph"),
                DashResolution("甲一乙", ambiguous=True),
            ),
            (
                "unknown-length-beside-dash-ambiguous",
                "甲乙一丙",
                ("glyph", "long", "glyph", "dash", "glyph"),
                DashResolution("甲乙一丙", ambiguous=True),
            ),
            (
                "between-ascii-untouched",
                "A一B",
                ("glyph", "dash", "glyph"),
                DashResolution("A一B", ambiguous=False),
            ),
            (
                "without-numeral-untouched",
                "甲乙",
                ("glyph", "dash", "glyph"),
                DashResolution("甲乙", ambiguous=False),
            ),
        ]
        for label, text, parts, expected in cases:
            actual = resolve_dashes(text, _glyph_row(*parts))
            assert actual == expected, f"case {label!r}: got {actual!r}"

    def test_bars_are_found_with_length_and_thickness(self):
        bitmap = _glyph_row("glyph", "dash", "glyph", "yi")

        bars = find_isolated_bars(bitmap)

        assert [(bar.length, bar.thickness) for bar in bars] == [(24, 3), (30, 2)]


class TestDashRuleInParse:
    def test_dash_rule_applies_to_bitmap_reading_only(self):
        bitmap_page = _page_with_bitmaps(_glyph_row("glyph", "dash", "glyph"))
        with _fake_ocr(lambda image: "甲一乙"):
            bitmap_result = _parse(bitmap_page)
        assert bitmap_result.transactions[0].merchant == "甲－乙"

        render_page = _page_with_bitmaps(None)
        with _fake_ocr(lambda image: "甲一乙"):
            render_result = _parse(render_page)
        assert render_result.transactions[0].merchant == "甲一乙"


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
    def test_trims_single_extra_trailing_letter_and_preceding_space(self):
        image = _latin_row(2)
        tight_boxes = _latin_boxes("ABC")
        tight_boxes[-1] = OcrBox("C", 36, image.width - 1)  # overlaps second blob
        assert trim_extra_trailing_latin("甲ABC", tight_boxes, image) == "甲AB"

        spaced_boxes = _latin_boxes("AB") + [OcrBox("C", 38, image.width - 1)]
        assert trim_extra_trailing_latin("甲AB C", spaced_boxes, image) == "甲AB"

    def test_leaves_matching_or_ambiguous_trailing_latin_unchanged(self):
        tight_1px_image = Image.new("L", (60, 36), 255)
        draw = ImageDraw.Draw(tight_1px_image)
        draw.rectangle((2, 5, 21, 24), fill=0)
        for x in (26, 38, 47):  # the last two blobs are 1 px apart
            draw.rectangle((x, 10, x + 7, 24), fill=0)

        two_blob_image = _latin_row(2)
        glyph_in_ink_boxes = [OcrBox("甲", 2, 28)] + _latin_boxes("ABC")[1:]
        glyph_in_ink_boxes[-1] = OcrBox("C", 36, two_blob_image.width - 1)

        cases = [
            (
                "one-px-apart-blobs",
                "甲ABC",
                [
                    OcrBox("甲", 2, 22),
                    OcrBox("A", 26, 34),
                    OcrBox("B", 38, 46),
                    OcrBox("C", 47, 55),
                ],
                tight_1px_image,
            ),
            ("matching-blobs", "甲ABC", _latin_boxes("ABC"), _latin_row(3)),
            (
                "two-extra-letters",
                "甲ABC",
                _latin_boxes("A") + [OcrBox("B", 26, 34), OcrBox("C", 28, 34)],
                _latin_row(1),
            ),
            ("disagreeing-boxes", "甲ABC", _latin_boxes("AB"), two_blob_image),
            ("latin-only-text", "ABC", _latin_boxes("ABC"), two_blob_image),
            ("no-trailing-latin", "甲乙", _latin_boxes(""), two_blob_image),
            (
                "misplaced-letter-box",
                "甲ABC",
                [
                    OcrBox("甲", 2, 22),
                    OcrBox("A", 38, 39),
                    OcrBox("B", 38, 46),
                    OcrBox("C", 50, 58),
                ],
                _latin_row(3),
            ),
            ("glyph-box-inside-ink", "甲ABC", glyph_in_ink_boxes, two_blob_image),
            ("no-boxes", "甲ABC", [], two_blob_image),
        ]
        for label, text, boxes, image in cases:
            actual = trim_extra_trailing_latin(text, boxes, image)
            assert actual == text, f"case {label!r}: got {actual!r}"


class TestTrailingLatinInParse:
    def test_trailing_latin_check_runs_only_for_bitmap_with_trailing_latin(self):
        bitmap = _latin_row(2)
        bitmap_page = _page_with_bitmaps(bitmap)
        # Boxes are in the coordinates of the bordered image tesseract read.
        boxes = _latin_boxes("AB", offset=10) + [OcrBox("C", 46, bitmap.width + 9)]

        with (
            _fake_ocr(lambda image: "甲ABC"),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_boxes_from_image",
                return_value=boxes,
            ) as box_reader,
        ):
            result = _parse(bitmap_page)

        assert result.transactions[0].merchant == "甲AB"
        (call,) = box_reader.call_args_list
        assert call.args[0].size == (bitmap.width + 20, bitmap.height + 20)

        # Render reading without a bitmap skips box check.
        with (
            _fake_ocr(lambda image: "甲ABC"),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_boxes_from_image"
            ) as render_box_reader,
        ):
            render_result = _parse(_page_with_bitmaps(None))
        assert render_result.transactions[0].merchant == "甲ABC"
        render_box_reader.assert_not_called()

        # Bitmap reading without trailing latin skips box check.
        with (
            _fake_ocr(lambda image: "甲乙"),
            patch(
                "ccas.parser.banks.ctbc_v1.extract_boxes_from_image"
            ) as cjk_box_reader,
        ):
            _parse(_page_with_bitmaps(_latin_row(2)))
        cjk_box_reader.assert_not_called()
