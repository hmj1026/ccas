"""Collect text transactions and account for their source lines in a single scan."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from re import Pattern

from ccas.parser.bill_summary import ExtractedTransactionRows
from ccas.parser.pages import StatementPage
from ccas.parser.result import TransactionItem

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
class StatementSpan:
    """Half-open character range [start, end) within the scanner's page text."""

    page_index: int
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class UnmatchedRowPolicy:
    """Date-led candidate shapes and deliberately ignored line shapes."""

    date_led: Pattern[str]
    ignorable_line: IgnorableLine = lambda _line: False


def _split_newlines(text: str) -> list[str]:
    return text.split("\n")


class StatementLineScanner:
    """Collect parsed transactions, intentional skips and unmatched lines together.

    The page text transform and line splitter are fixed at construction, so the
    ``(page_index, line_index)`` coordinates extraction consumes are the same
    coordinates :meth:`finish` checks; they cannot drift apart.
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
        self._rows: list[TransactionItem] = []
        self._skipped_foreign = 0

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

    def _consume(self, source: StatementLine | StatementSpan) -> bool:
        if isinstance(source, StatementLine):
            self._consumed.add((source.page_index, source.line_index))
            return True
        if source.end <= source.start:
            return False
        starts = self._line_starts(source.page_index)
        start_line = bisect_right(starts, max(source.start, 0)) - 1
        stop_line = bisect_left(starts, source.end)
        for line_index in range(start_line, stop_line):
            self._consumed.add((source.page_index, line_index))
        return True

    def is_consumed(self, page_index: int, line_index: int) -> bool:
        return (page_index, line_index) in self._consumed

    def add(
        self,
        item: TransactionItem | None,
        source: StatementLine | StatementSpan,
        *,
        related_lines: Sequence[int] = (),
    ) -> bool:
        """Record a transaction and all its source lines only if parsing succeeded."""
        if item is None or not self._consume(source):
            return False
        self._consumed.update((source.page_index, index) for index in related_lines)
        self._rows.append(item)
        return True

    def skip(
        self, source: StatementLine | StatementSpan, *, foreign: bool = False
    ) -> None:
        """Exclude a known non-transaction or an intentionally omitted foreign row."""
        consumed = self._consume(source)
        if consumed and foreign:
            self._skipped_foreign += 1

    def finish(self) -> ExtractedTransactionRows:
        """Finish the scan for span-based extractors and exclude late consumption."""
        for _ in self._remaining:
            pass
        return ExtractedTransactionRows.from_rows(
            self._rows,
            skipped_foreign_txn_count=self._skipped_foreign,
            unmatched_row_count=len(self._candidates - self._consumed),
        )
