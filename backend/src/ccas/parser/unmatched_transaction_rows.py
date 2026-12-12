"""Shared detection for date-led statement lines that are not transaction rows."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from re import Pattern

from ccas.parser.pages import StatementPage
from ccas.parser.result import QualityFinding

IgnorableLine = Callable[[str], bool]


@dataclass(frozen=True, slots=True)
class StatementLine:
    page_index: int
    line_index: int
    text: str

    @property
    def stripped(self) -> str:
        return self.text.strip()


def iter_statement_page_lines(
    pages: Sequence[StatementPage],
    *,
    page_text_transform: Callable[[int, str], str] | None = None,
    line_splitter: Callable[[str], list[str]] | None = None,
) -> Iterator[StatementLine]:
    """Yield non-empty stripped lines with stable indices from ``split(\"\\n\")``."""
    split = line_splitter or (lambda text: text.split("\n"))
    for page_index, page in enumerate(pages):
        raw = page.text() or ""
        if page_text_transform is not None:
            raw = page_text_transform(page_index, raw)
        for line_index, text in enumerate(split(raw)):
            if text.strip():
                yield StatementLine(page_index, line_index, text)


def iter_statement_lines(
    pages: Sequence[StatementPage],
    *,
    page_text_transform: Callable[[int, str], str] | None = None,
    line_splitter: Callable[[str], list[str]] | None = None,
) -> Iterator[StatementLine]:
    """Backward-compatible alias for :func:`iter_statement_page_lines`."""
    return iter_statement_page_lines(
        pages,
        page_text_transform=page_text_transform,
        line_splitter=line_splitter,
    )


@dataclass(frozen=True, slots=True)
class UnmatchedRowPolicy:
    """Date-led candidate shapes and deliberately ignored line shapes."""

    date_led: Pattern[str]
    ignorable_line: IgnorableLine = lambda _line: False


class ConsumedStatementLines:
    """Lines already used when building transactions (same pass as extraction)."""

    def __init__(self) -> None:
        self._lines: set[tuple[int, int]] = set()

    def consume(self, page_index: int, line_index: int) -> None:
        self._lines.add((page_index, line_index))

    def consume_range(self, page_index: int, start_line: int, end_line: int) -> None:
        for line_index in range(start_line, end_line + 1):
            self._lines.add((page_index, line_index))

    def consume_text_span(
        self, page_index: int, page_text: str, start: int, end: int
    ) -> None:
        if end < start:
            return
        start_line = page_text.count("\n", 0, max(start, 0))
        end_line = start_line + page_text[start:end].count("\n")
        self.consume_range(page_index, start_line, end_line)

    def is_consumed(self, page_index: int, line_index: int) -> bool:
        return (page_index, line_index) in self._lines


def count_unmatched_transaction_lines(
    pages: Sequence[StatementPage],
    policy: UnmatchedRowPolicy,
    consumed: ConsumedStatementLines,
    *,
    page_text_transform: Callable[[int, str], str] | None = None,
    line_splitter: Callable[[str], list[str]] | None = None,
    line_in_section: Callable[[StatementLine], bool] | None = None,
) -> int:
    """Count date-led lines in-section that extraction did not mark consumed."""
    count = 0
    for line_ctx in iter_statement_page_lines(
        pages,
        page_text_transform=page_text_transform,
        line_splitter=line_splitter,
    ):
        stripped = line_ctx.stripped
        if line_in_section is not None and not line_in_section(line_ctx):
            continue
        if consumed.is_consumed(line_ctx.page_index, line_ctx.line_index):
            continue
        if policy.ignorable_line(stripped):
            continue
        if policy.date_led.match(stripped):
            count += 1
    return count


def unmatched_line_shapes(
    pages: Sequence[StatementPage],
    policy: UnmatchedRowPolicy,
    consumed: ConsumedStatementLines,
    *,
    page_text_transform: Callable[[int, str], str] | None = None,
    line_splitter: Callable[[str], list[str]] | None = None,
    line_in_section: Callable[[StatementLine], bool] | None = None,
    categorize: Callable[[str], str] | None = None,
) -> Counter[str]:
    """Shape buckets for lines that would count as unmatched (counts only)."""
    classify = categorize or (lambda line: "date-led, unclassified")
    shapes: Counter[str] = Counter()
    for line_ctx in iter_statement_page_lines(
        pages,
        page_text_transform=page_text_transform,
        line_splitter=line_splitter,
    ):
        stripped = line_ctx.stripped
        if line_in_section is not None and not line_in_section(line_ctx):
            continue
        if consumed.is_consumed(line_ctx.page_index, line_ctx.line_index):
            continue
        if policy.ignorable_line(stripped):
            continue
        if policy.date_led.match(stripped):
            shapes[classify(stripped)] += 1
    return shapes


_UNMATCHED_ROW_REASON = "有 {count} 筆日期開頭的明細列無法符合交易格式"


def quality_findings_for_unmatched_row_count(
    count: int | None,
) -> tuple[QualityFinding, ...]:
    if count is None or count <= 0:
        return ()
    return (
        QualityFinding(
            _UNMATCHED_ROW_REASON.format(count=count),
            blocking=False,
        ),
    )
