"""Single-pass tracking of statement lines and the date-led rows nobody consumed."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from re import Pattern

from ccas.parser.pages import StatementPage

IgnorableLine = Callable[[str], bool]


@dataclass(frozen=True, slots=True)
class StatementLine:
    page_index: int
    line_index: int
    text: str

    @property
    def stripped(self) -> str:
        return self.text.strip()


@dataclass(frozen=True, slots=True)
class UnmatchedRowPolicy:
    """Date-led candidate shapes and deliberately ignored line shapes."""

    date_led: Pattern[str]
    ignorable_line: IgnorableLine = lambda _line: False


def _split_newlines(text: str) -> list[str]:
    return text.split("\n")


class StatementLineScanner:
    """One view of a statement's lines for both extraction and unmatched counting.

    The page text transform and line splitter are fixed at construction, so the
    ``(page_index, line_index)`` coordinates extraction consumes are the same
    coordinates :meth:`unmatched_count` checks; they cannot drift apart.
    """

    def __init__(
        self,
        pages: Sequence[StatementPage],
        policy: UnmatchedRowPolicy,
        *,
        section_bounds: Callable[[str], tuple[int, int]] | None = None,
        page_text_transform: Callable[[int, str], str] | None = None,
        line_splitter: Callable[[str], list[str]] | None = None,
    ) -> None:
        split = line_splitter or _split_newlines
        texts: list[str] = []
        for page_index, page in enumerate(pages):
            raw = page.text() or ""
            if page_text_transform is not None:
                raw = page_text_transform(page_index, raw)
            texts.append(raw)
        self._page_texts = tuple(texts)
        self._page_lines = tuple(tuple(split(text)) for text in self._page_texts)
        self._split = split
        self._policy = policy
        self._section_bounds = section_bounds
        self._starts: dict[int, list[int]] = {}
        self._remaining = self._scan()
        self._candidates: set[tuple[int, int]] = set()
        self._consumed: set[tuple[int, int]] = set()

    @property
    def page_count(self) -> int:
        return len(self._page_texts)

    def page_text(self, page_index: int) -> str:
        """The page text after the scanner's transform."""
        return self._page_texts[page_index]

    def page_lines(self, page_index: int) -> tuple[str, ...]:
        """All split lines of a page, blank ones included, by line index."""
        return self._page_lines[page_index]

    def lines(self) -> Iterator[StatementLine]:
        """Iterate the remaining non-blank lines once, with stable indices."""
        return self._remaining

    def _line_starts(self, page_index: int) -> list[int]:
        if page_index not in self._starts:
            offset = 0
            starts = []
            # splitlines accepts multi-character separators such as CRLF.
            if self._split is str.splitlines:
                for segment in self.page_text(page_index).splitlines(keepends=True):
                    starts.append(offset)
                    offset += len(segment)
            else:
                for line in self.page_lines(page_index):
                    starts.append(offset)
                    offset += len(line) + 1
            self._starts[page_index] = starts
        return self._starts[page_index]

    def _scan(self) -> Iterator[StatementLine]:
        for page_index, lines in enumerate(self._page_lines):
            bounds = (
                self._section_bounds(self.page_text(page_index))
                if self._section_bounds
                else None
            )
            for index, text in enumerate(lines):
                stripped = text.strip()
                if not stripped:
                    continue
                yield StatementLine(page_index, index, text)
                if self.is_consumed(page_index, index):
                    continue
                if bounds:
                    start = self._line_starts(page_index)[index]
                    if start < bounds[0] or start + len(text) > bounds[1]:
                        continue
                if self._policy.date_led.match(
                    stripped
                ) and not self._policy.ignorable_line(stripped):
                    self._candidates.add((page_index, index))

    def consume(self, page_index: int, line_index: int) -> None:
        self._consumed.add((page_index, line_index))

    def consume_range(self, page_index: int, start_line: int, end_line: int) -> None:
        for line_index in range(start_line, end_line + 1):
            self._consumed.add((page_index, line_index))

    def consume_text_span(self, page_index: int, start: int, end: int) -> None:
        """Consume the lines a character span of :meth:`page_text` covers."""
        if end < start:
            return
        starts = self._line_starts(page_index)
        start_line = bisect_right(starts, max(start, 0)) - 1
        end_line = bisect_right(starts, end) - 1
        self.consume_range(page_index, start_line, end_line)

    def is_consumed(self, page_index: int, line_index: int) -> bool:
        return (page_index, line_index) in self._consumed

    def unmatched_count(self) -> int:
        """Finish the scan for span-based extractors and exclude late consumption."""
        for _ in self._remaining:
            pass
        return len(self._candidates - self._consumed)
