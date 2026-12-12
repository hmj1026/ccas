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

from ccas.parser.banks.ctbc_v1 import CtbcV1Parser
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
