"""Every way one parser can end leaves the rules gate trying the next one.

`evaluate_rules` walks the candidate parsers in order. One parser's outcome
(no match, an exception from `can_parse` or `parse`, a zero-balance skip) must
not stop later parsers or change how its own attempt is logged; only a
produced candidate (accepted, or rejected by the quality gate) ends the walk.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import pytest

from ccas.parser.base import BankParser, ParseError
from ccas.parser.candidate_gate import Accepted, Rejected, ZeroBalance, evaluate_rules
from ccas.parser.pages import StatementPages
from ccas.parser.result import ParseResult, QualityFinding
from ccas.parser.zero_balance import ZeroBalanceStatement

_GATE_LOGGER = "ccas.parser.candidate_gate"
_SUMMARY = "所有 parser 均無法匹配"


@dataclass(frozen=True)
class _Outcome:
    """How one parser's attempt ends and what the gate must do with it."""

    name: str
    ends_walk: bool
    log_level: int
    logs_traceback: bool = False


_OUTCOMES = (
    _Outcome("no_match", ends_walk=False, log_level=logging.DEBUG),
    _Outcome(
        "can_parse_raises",
        ends_walk=False,
        log_level=logging.ERROR,
        logs_traceback=True,
    ),
    _Outcome("parse_error", ends_walk=False, log_level=logging.ERROR),
    _Outcome(
        "parse_crashes", ends_walk=False, log_level=logging.ERROR, logs_traceback=True
    ),
    _Outcome("zero_balance", ends_walk=False, log_level=logging.INFO),
    _Outcome("accepted", ends_walk=True, log_level=logging.INFO),
    _Outcome("gate_rejected", ends_walk=True, log_level=logging.WARNING),
)
_OUTCOME_BY_NAME = {o.name: o for o in _OUTCOMES}
_NON_ENDING = tuple(o for o in _OUTCOMES if not o.ends_walk)
_ENDING = tuple(o for o in _OUTCOMES if o.ends_walk)


class _ScriptedParser(BankParser):
    def __init__(self, bank_code: str, outcome: _Outcome) -> None:
        self.bank_code = bank_code
        self.version = "v1"
        self.outcome = outcome.name
        self.calls: list[str] = []

    def can_parse(self, pages: StatementPages) -> bool:
        self.calls.append("can_parse")
        if self.outcome == "can_parse_raises":
            raise RuntimeError("broken pages")
        return self.outcome != "no_match"

    def parse(self, pages: StatementPages) -> ParseResult:
        self.calls.append("parse")
        if self.outcome == "parse_error":
            raise ParseError("帳單摘要缺失", reason="找不到帳單月份")
        if self.outcome == "parse_crashes":
            raise RuntimeError("crash")
        if self.outcome == "zero_balance":
            raise ZeroBalanceStatement(reason="測試零結帳單略過")
        return ParseResult(
            bank_code=self.bank_code,
            billing_month="2026-03",
            total_amount=0,
            due_date=date(2026, 4, 15),
            transactions=(),
        )

    def quality_checks(self, result: ParseResult) -> tuple[QualityFinding, ...]:
        if self.outcome == "gate_rejected":
            return (QualityFinding("測試：總額與明細不符", blocking=True),)
        return ()


def _attempt_records(
    records: Sequence[logging.LogRecord], bank_code: str
) -> list[logging.LogRecord]:
    return [
        record
        for record in records
        if bank_code in record.getMessage() and _SUMMARY not in record.getMessage()
    ]


def _assert_sequence_isolated(
    sequence: tuple[_Outcome, ...], caplog: pytest.LogCaptureFixture
) -> None:
    label = ">".join(o.name for o in sequence)
    caplog.clear()
    parsers = [
        _ScriptedParser(f"BANK{index}", outcome)
        for index, outcome in enumerate(sequence)
    ]
    walk_end = next(
        (index for index, outcome in enumerate(sequence) if outcome.ends_walk), None
    )
    tried = parsers if walk_end is None else parsers[: walk_end + 1]

    with caplog.at_level(logging.DEBUG, logger=_GATE_LOGGER):
        verdict = evaluate_rules(
            StatementPages((), "bill.pdf"), parsers, pdf_filename="bill.pdf"
        )

    assert [bool(parser.calls) for parser in parsers] == [
        parser in tried for parser in parsers
    ], f"case {label!r}: tried parsers mismatch"

    if walk_end is not None:
        expected_type = Accepted if sequence[walk_end].name == "accepted" else Rejected
        assert isinstance(verdict, expected_type), f"case {label!r}: verdict type"
        assert verdict.candidate is not None, f"case {label!r}: expected candidate"
        assert verdict.candidate.bank_code == parsers[walk_end].bank_code, label
    else:
        if all(outcome.name == "zero_balance" for outcome in sequence):
            assert isinstance(verdict, ZeroBalance), (
                f"case {label!r}: expected ZeroBalance"
            )
        else:
            assert isinstance(verdict, Rejected), f"case {label!r}: expected Rejected"
            assert verdict.candidate is None, f"case {label!r}: expected no candidate"
        positions = [verdict.reason.index(f"{p.bank_code}/v1") for p in parsers]
        assert positions == sorted(positions), f"case {label!r}: reason order"

    for parser, outcome in zip(tried, sequence, strict=False):
        records = _attempt_records(caplog.records, parser.bank_code)
        assert max(record.levelno for record in records) == outcome.log_level, (
            label,
            parser.bank_code,
            outcome.name,
        )
        assert any(record.exc_info for record in records) == outcome.logs_traceback, (
            label,
            parser.bank_code,
            outcome.name,
        )

    summaries = [r for r in caplog.records if _SUMMARY in r.getMessage()]
    assert len(summaries) == (1 if walk_end is None else 0), label
    assert all(record.levelno == logging.WARNING for record in summaries), label


@pytest.mark.parametrize("outcome", _OUTCOMES, ids=lambda o: o.name)
def test_single_parser_outcome_is_isolated(
    outcome: _Outcome, caplog: pytest.LogCaptureFixture
) -> None:
    _assert_sequence_isolated((outcome,), caplog)


def test_every_non_ending_outcome_falls_through_to_accepted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    accepted = _OUTCOME_BY_NAME["accepted"]
    for first in _NON_ENDING:
        _assert_sequence_isolated((first, accepted), caplog)
    for first in _NON_ENDING:
        for second in _NON_ENDING:
            _assert_sequence_isolated((first, second, accepted), caplog)


def test_every_non_ending_outcome_falls_through_to_gate_rejected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate_rejected = _OUTCOME_BY_NAME["gate_rejected"]
    for first in _NON_ENDING:
        _assert_sequence_isolated((first, gate_rejected), caplog)
    for first, second in zip(_NON_ENDING, reversed(_NON_ENDING), strict=True):
        _assert_sequence_isolated((first, second, gate_rejected), caplog)


def test_terminal_outcomes_short_circuit_remaining_parsers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    for terminal in _ENDING:
        for trailing in _OUTCOMES:
            _assert_sequence_isolated((terminal, trailing), caplog)
    no_match = _OUTCOME_BY_NAME["no_match"]
    parse_error = _OUTCOME_BY_NAME["parse_error"]
    for terminal in _ENDING:
        _assert_sequence_isolated((no_match, terminal, parse_error), caplog)
        _assert_sequence_isolated((terminal, no_match, parse_error), caplog)


def test_all_zero_balance_sequences_return_zero_balance_verdict(
    caplog: pytest.LogCaptureFixture,
) -> None:
    zb = _OUTCOME_BY_NAME["zero_balance"]
    _assert_sequence_isolated((zb, zb), caplog)
    _assert_sequence_isolated((zb, zb, zb), caplog)


def test_exhausted_non_ending_sequences_return_ordered_rejected_verdict(
    caplog: pytest.LogCaptureFixture,
) -> None:
    zb = _OUTCOME_BY_NAME["zero_balance"]
    for first in _NON_ENDING:
        for second in _NON_ENDING:
            if first == zb and second == zb:
                continue
            _assert_sequence_isolated((first, second), caplog)
    _assert_sequence_isolated(
        (
            _OUTCOME_BY_NAME["can_parse_raises"],
            _OUTCOME_BY_NAME["parse_crashes"],
            zb,
        ),
        caplog,
    )
    _assert_sequence_isolated(
        (
            zb,
            _OUTCOME_BY_NAME["no_match"],
            _OUTCOME_BY_NAME["parse_error"],
        ),
        caplog,
    )
