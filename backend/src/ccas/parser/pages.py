"""PDF page boundary shared by statement parsers."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from re import Pattern
from typing import TYPE_CHECKING, Any, Protocol, overload

import pdfplumber
from pdfminer.pdftypes import (
    LITERALS_ASCII85_DECODE,
    LITERALS_ASCIIHEX_DECODE,
    LITERALS_FLATE_DECODE,
    LITERALS_LZW_DECODE,
    LITERALS_RUNLENGTH_DECODE,
    resolve1,
)
from pdfminer.psparser import PSLiteral
from pdfplumber.page import Page
from PIL import Image, ImageOps

if TYPE_CHECKING:
    from ccas.parser.base import PdfInput

logger = logging.getLogger(__name__)

# Stream filters whose decoded output is the mask's raw bit rows.
_RAW_BIT_FILTERS = frozenset(
    LITERALS_FLATE_DECODE
    + LITERALS_LZW_DECODE
    + LITERALS_ASCII85_DECODE
    + LITERALS_ASCIIHEX_DECODE
    + LITERALS_RUNLENGTH_DECODE
)


class RenderedPage(Protocol):
    """Rendered page image returned by the underlying PDF adapter."""

    original: Image.Image


class StatementPage(Protocol):
    """The page operations consumed by bank parsers."""

    @property
    def bbox(self) -> tuple[float, float, float, float]: ...

    @property
    def images(self) -> Sequence[Mapping[str, Any]]: ...

    def text(self) -> str: ...

    def tables(self) -> list[list[list[str | None]]]: ...

    def words(self) -> list[dict[str, Any]]: ...

    def search(
        self,
        pattern: str | Pattern[str],
        *,
        regex: bool = True,
        return_chars: bool = True,
        return_groups: bool = True,
    ) -> list[dict[str, Any]]: ...

    def crop(self, bbox: tuple[float, float, float, float]) -> StatementPage: ...

    def to_image(self, *, resolution: int) -> RenderedPage: ...


@dataclass(frozen=True, slots=True, init=False)
class StatementPages(Sequence[StatementPage]):
    """Read-only pages extracted from one statement PDF, with its source name."""

    _pages: tuple[StatementPage, ...]
    source_name: str

    def __init__(self, pages: Sequence[StatementPage], source_name: str) -> None:
        object.__setattr__(self, "_pages", tuple(pages))
        object.__setattr__(self, "source_name", source_name)

    @overload
    def __getitem__(self, index: int) -> StatementPage: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[StatementPage, ...]: ...

    def __getitem__(
        self, index: int | slice
    ) -> StatementPage | tuple[StatementPage, ...]:
        return self._pages[index]

    def __len__(self) -> int:
        return len(self._pages)


class _PdfPlumberPage:
    """Translate pdfplumber's page API into the parser page protocol."""

    __slots__ = ("_page",)

    def __init__(self, page: Page) -> None:
        self._page = page

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return self._page.bbox

    @property
    def images(self) -> Sequence[Mapping[str, Any]]:
        return self._page.images

    def text(self) -> str:
        return self._page.extract_text() or ""

    def tables(self) -> list[list[list[str | None]]]:
        return self._page.extract_tables()

    def words(self) -> list[dict[str, Any]]:
        return self._page.extract_words()

    def search(
        self,
        pattern: str | Pattern[str],
        *,
        regex: bool = True,
        return_chars: bool = True,
        return_groups: bool = True,
    ) -> list[dict[str, Any]]:
        return self._page.search(
            pattern,
            regex=regex,
            return_chars=return_chars,
            return_groups=return_groups,
        )

    def crop(self, bbox: tuple[float, float, float, float]) -> StatementPage:
        return _PdfPlumberPage(self._page.crop(bbox))

    def to_image(self, *, resolution: int) -> RenderedPage:
        return self._page.to_image(resolution=resolution)


def image_mask_bitmap(image: Mapping[str, Any]) -> Image.Image | None:
    """Decode an embedded 1-bit image mask from ``StatementPage.images``.

    Returns the image at its own pixel size as a grayscale ("L") bitmap with
    ink 0 and background 255, honouring the mask's ``/Decode`` array (a mask
    may mark ink with either sample value). Returns ``None`` when the entry has
    no stream (test fakes), is not a 1-bit image mask, or cannot be decoded;
    callers then fall back to a page render.
    """
    stream = image.get("stream")
    if stream is None:
        return None
    try:
        attrs = {key: resolve1(value) for key, value in stream.attrs.items()}
        if not _is_true(attrs.get("ImageMask", attrs.get("IM"))):
            return None
        width = int(attrs.get("Width", attrs.get("W", 0)))
        height = int(attrs.get("Height", attrs.get("H", 0)))
        decode = attrs.get("Decode", attrs.get("D"))
        ink_bit = 1 if decode is not None and list(resolve1(decode))[:1] == [1] else 0
        unsupported = [
            name for name, _ in stream.get_filters() if name not in _RAW_BIT_FILTERS
        ]
        if unsupported:
            # pdfminer passes JBIG2/JPX/DCT data through undecoded; read as raw
            # bits it would be a garbage bitmap that OCRs to plausible text.
            logger.warning(
                "embedded image mask filter unsupported: filters=%s",
                [getattr(name, "name", str(name)) for name in unsupported],
            )
            return None
        data = stream.get_data()
        row_bytes = (width + 7) // 8
        if width <= 0 or height <= 0 or len(data) < row_bytes * height:
            logger.warning(
                "embedded image mask unreadable: width=%d height=%d bytes=%d",
                width,
                height,
                len(data),
            )
            return None
        # Mode "1" unpacks rows padded to whole bytes, bit 1 -> 255.
        bitmap = Image.frombytes("1", (width, height), data[: row_bytes * height])
        gray = bitmap.convert("L")
        return ImageOps.invert(gray) if ink_bit == 1 else gray
    except Exception as exc:  # noqa: BLE001 -- PDF stream decoders raise varied errors
        logger.warning(
            "embedded image mask decode failed: error_type=%s",
            type(exc).__name__,
            exc_info=True,
        )
        return None


def _is_true(value: object) -> bool:
    return value is True or (isinstance(value, PSLiteral) and value.name == "true")


def _source_name(pdf: PdfInput) -> str:
    if isinstance(pdf, Path):
        return pdf.name
    return Path(pdf.name).name


@contextmanager
def open_statement_pages(pdf: PdfInput) -> Iterator[StatementPages]:
    """Open a PDF once and expose its pages for the duration of the context."""

    source_name = _source_name(pdf)
    with pdfplumber.open(pdf) as opened_pdf:
        yield StatementPages(
            tuple(_PdfPlumberPage(page) for page in opened_pdf.pages), source_name
        )
