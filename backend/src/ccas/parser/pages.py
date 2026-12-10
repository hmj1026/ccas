"""PDF page boundary shared by statement parsers."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from re import Pattern
from typing import TYPE_CHECKING, Any, Protocol, overload

import pdfplumber
from pdfplumber.page import Page
from PIL import Image

if TYPE_CHECKING:
    from ccas.parser.base import PdfInput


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
