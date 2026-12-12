"""Shared detection for date-led statement lines that are not transaction rows."""

from __future__ import annotations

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


def iter_statement_lines(
    pages: Sequence[StatementPage],
    *,
    page_text_transform: Callable[[int, str], str] | None = None,
) -> Iterator[StatementLine]:
    for page_index, page in enumerate(pages):
        raw = page.text() or ""
        if page_text_transform is not None:
            raw = page_text_transform(page_index, raw)
        for line_index, text in enumerate(raw.splitlines()):
            if text.strip():
                yield StatementLine(page_index, line_index, text)


@dataclass(frozen=True, slots=True)
class UnmatchedRowPolicy:
    """Date-led line shapes, recognized transaction rows, and deliberate skips."""

    date_led: Pattern[str]
    row_recognized: Callable[[str], bool]
    ignorable_line: IgnorableLine = lambda _line: False


class UnmatchedRowCounter:
    def __init__(self, policy: UnmatchedRowPolicy) -> None:
        self._policy = policy
        self._count = 0

    def observe(self, line: str, *, matched_row: bool, ignored: bool = False) -> None:
        if ignored or matched_row:
            return
        stripped = line.strip()
        if not stripped or self._policy.ignorable_line(stripped):
            return
        if not self._policy.date_led.match(stripped):
            return
        if self._policy.row_recognized(stripped):
            return
        self._count += 1

    @property
    def count(self) -> int:
        return self._count


def count_unmatched_date_led_lines(
    pages: Sequence[StatementPage],
    policy: UnmatchedRowPolicy,
    *,
    page_text_transform: Callable[[str], str] | None = None,
    line_state: Callable[[StatementLine], object | None] | None = None,
    should_ignore_line: Callable[[StatementLine, object | None], bool] | None = None,
) -> int:
    counter = UnmatchedRowCounter(policy)
    for page_index, page in enumerate(pages):
        raw = page.text() or ""
        if page_text_transform is not None:
            raw = page_text_transform(raw)
        for line_index, text in enumerate(raw.splitlines()):
            if not text.strip():
                continue
            ctx = StatementLine(page_index, line_index, text)
            state = line_state(ctx) if line_state is not None else None
            if should_ignore_line is not None and should_ignore_line(ctx, state):
                counter.observe(text, matched_row=False, ignored=True)
                continue
            matched = policy.row_recognized(text.strip())
            counter.observe(text, matched_row=matched, ignored=False)
    return counter.count


_UNMATCHED_ROW_REASON = "有 {count} 筆日期開頭的明細列無法符合交易格式"


def quality_findings_for_unmatched_row_count(count: int) -> tuple[QualityFinding, ...]:
    if count <= 0:
        return ()
    return (
        QualityFinding(
            _UNMATCHED_ROW_REASON.format(count=count),
            blocking=False,
        ),
    )


def _line_matches_any(pattern: Pattern[str], line: str) -> bool:
    return pattern.search(line) is not None


def _make_row_recognized(*patterns: Pattern[str]) -> Callable[[str], bool]:
    return lambda line: any(_line_matches_any(pattern, line) for pattern in patterns)
