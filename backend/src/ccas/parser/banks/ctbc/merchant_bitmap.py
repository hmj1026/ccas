"""Corrections to CTBC merchant OCR text that are decided by the bitmap.

CTBC prints each merchant description as an embedded 1-bit bitmap. Some OCR
errors cannot be fixed from the text alone without damaging correct rows, but
the bitmap shows which reading is right. Every helper here takes the bitmap as
a grayscale image with dark ink on white, at its native size, and leaves the
text unchanged whenever the bitmap does not settle the question.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from PIL import Image

from ccas.parser.ocr import OcrBox

_INK_THRESHOLD = 128

# A bar is a run of columns whose ink lies in one thin horizontal band, with a
# blank column on each side (a bar glued to a glyph is not isolated).
_BAR_MAX_BAND_ROWS = 4
_BAR_MIN_LENGTH = 8

# Native-size bar geometry of the CTBC bitmap font, measured over every
# distinct merchant bitmap of 130 local statements: the full-width dash U+FF0D
# is 24 px long and 3 px thick (123 bars), the numeral U+4E00 30 px long and
# 2 px thick (26 bars). No other bar came within 3 px of either length.
_DASH_LENGTHS = range(23, 26)
_DASH_THICKNESS = 3
_YI_LENGTHS = range(29, 32)
_YI_THICKNESS = 2

_YI = "一"
_FULLWIDTH_DASH = "－"
# Characters tesseract emits for a horizontal bar; each must map to one bar.
_BAR_TOKENS = frozenset({_YI, "-", _FULLWIDTH_DASH})
_ASCII_ALNUM = re.compile(r"[A-Za-z0-9]")

# A run of Latin letters (spaces allowed inside) ending the text, after a
# character of another script.
_TRAILING_LATIN = re.compile(r"(?<=[^A-Za-z ])([A-Za-z][A-Za-z ]*)\s*$")
_LATIN_LETTER = re.compile(r"[A-Za-z]")
_BLOB_MAX_INNER_GAP = 1


@dataclass(frozen=True, slots=True)
class Bar:
    """An isolated horizontal bar in a bitmap (pixels, native size)."""

    x: int
    length: int
    thickness: int
    top: int


@dataclass(frozen=True, slots=True)
class DashResolution:
    """Text after the dash rule; ``ambiguous`` when the bitmap could not decide."""

    text: str
    ambiguous: bool


def _ink_rows_by_column(bitmap: Image.Image) -> list[list[int]]:
    gray = bitmap.convert("L")
    width, height = gray.size
    pixels = gray.tobytes()
    columns: list[list[int]] = [[] for _ in range(width)]
    for y in range(height):
        row = pixels[y * width : (y + 1) * width]
        for x, value in enumerate(row):
            if value < _INK_THRESHOLD:
                columns[x].append(y)
    return columns


def find_isolated_bars(bitmap: Image.Image) -> list[Bar]:
    """Return the isolated horizontal bars of ``bitmap``, left to right."""
    columns = _ink_rows_by_column(bitmap)
    width = len(columns)

    def thin(rows: list[int]) -> bool:
        return bool(rows) and rows[-1] - rows[0] < _BAR_MAX_BAND_ROWS

    bars: list[Bar] = []
    x = 0
    while x < width:
        if not thin(columns[x]):
            x += 1
            continue
        start = x
        band_top = columns[x][0]
        top, bottom = columns[x][0], columns[x][-1]
        while x < width and thin(columns[x]) and abs(columns[x][0] - band_top) <= 1:
            top = min(top, columns[x][0])
            bottom = max(bottom, columns[x][-1])
            x += 1
        left_blank = start == 0 or not columns[start - 1]
        right_blank = x >= width or not columns[x]
        if x - start >= _BAR_MIN_LENGTH and left_blank and right_blank:
            bars.append(Bar(start, x - start, bottom - top + 1, top))
        x = max(x, start + 1)
    return bars


def _bar_kind(bar: Bar) -> str | None:
    if bar.length in _DASH_LENGTHS and bar.thickness == _DASH_THICKNESS:
        return _FULLWIDTH_DASH
    if bar.length in _YI_LENGTHS and bar.thickness == _YI_THICKNESS:
        return _YI
    return None


def _between_ascii(text: str, index: int) -> bool:
    return (
        0 < index < len(text) - 1
        and _ASCII_ALNUM.match(text[index - 1]) is not None
        and _ASCII_ALNUM.match(text[index + 1]) is not None
    )


def has_trailing_latin_run(text: str) -> bool:
    """True when ``text`` ends in Latin letters that follow another script."""
    return _TRAILING_LATIN.search(text) is not None


def _ink_column_groups(
    bitmap: Image.Image, x0: int, x1: int, *, inner_gap: int = _BLOB_MAX_INNER_GAP
) -> int:
    """Count ink blobs between columns x0 and x1 (inclusive) by column projection.

    Groups separated by at most ``inner_gap`` blank columns are merged: the
    bitmap font leaves 1 px gaps inside some letters.
    """
    columns = _ink_rows_by_column(bitmap)
    groups: list[list[int]] = []
    for x in range(max(0, x0), min(len(columns), x1 + 1)):
        if not columns[x]:
            continue
        if groups and x - groups[-1][1] <= inner_gap + 1:
            groups[-1][1] = x
        else:
            groups.append([x, x])
    return len(groups)


def trim_extra_trailing_latin(
    text: str, boxes: Sequence[OcrBox], image: Image.Image
) -> str:
    """Drop one trailing Latin letter that the bitmap does not contain.

    Tesseract sometimes emits one more trailing Latin letter than is printed.
    ``boxes`` are tesseract's character boxes for ``image``, the image the
    text was read from. The last letter is dropped only when the text's
    trailing letters match the trailing letter boxes one for one and the ink
    under those boxes forms exactly one blob fewer; in every other case the
    text is returned unchanged.
    """
    match = _TRAILING_LATIN.search(text)
    if match is None:
        return text
    letters = [char for char in match.group(1) if char != " "]
    split = len(boxes)
    while split > 0 and _LATIN_LETTER.fullmatch(boxes[split - 1].char) is not None:
        split -= 1
    trailing = boxes[split:]
    if split == 0 or [box.char for box in trailing] != letters:
        return text
    expected = len(trailing) - 1
    under_boxes = _ink_column_groups(
        image, min(box.x0 for box in trailing), max(box.x1 for box in trailing)
    )
    # Tesseract can stack two letter boxes on one blob, so also count every
    # blob right of the preceding glyph, provided its box ends on blank paper.
    boundary = boxes[split - 1].x1 + 1
    columns = _ink_rows_by_column(image)
    if boundary >= len(columns) or columns[boundary]:
        return text
    after_glyph = _ink_column_groups(image, boundary, len(columns) - 1)
    if under_boxes != expected or after_glyph != expected:
        return text
    # A 1 px gap may be inside one letter or between two; when merging gaps
    # changed the count, the bitmap does not say which, so keep the text.
    if _ink_column_groups(image, boundary, len(columns) - 1, inner_gap=0) != expected:
        return text
    return text[: match.start(1)] + match.group(1).rstrip()[:-1].rstrip()


def resolve_dashes(text: str, bitmap: Image.Image) -> DashResolution:
    """Turn each ``一`` that the bitmap draws as a dash into ``－``.

    Tesseract reads both the full-width dash and the numeral one as ``一``;
    the font draws them as bars of different length and thickness. Bars are
    paired with the bar-like characters of ``text`` in reading order, and only
    when their counts match and every bar is of a known kind; otherwise the
    text is returned unchanged and marked ambiguous. A ``一`` between ASCII
    letters or digits is left for the hyphen rule of ``normalize_ocr_merchant``.
    """
    if _YI not in text:
        return DashResolution(text, ambiguous=False)
    tokens = [index for index, char in enumerate(text) if char in _BAR_TOKENS]
    kinds = [_bar_kind(bar) for bar in find_isolated_bars(bitmap)]
    if None in kinds or len(kinds) != len(tokens):
        return DashResolution(text, ambiguous=True)
    chars = list(text)
    for index, kind in zip(tokens, kinds, strict=True):
        if text[index] != _YI:
            if kind == _YI:
                return DashResolution(text, ambiguous=True)
            continue
        if kind == _FULLWIDTH_DASH and not _between_ascii(text, index):
            chars[index] = _FULLWIDTH_DASH
    return DashResolution("".join(chars), ambiguous=False)
