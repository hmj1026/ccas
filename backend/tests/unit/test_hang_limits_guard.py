"""AST guard against hang limits so short that a busy machine reaches them.

Past incidents, all with correct production code:
- ``200ff27``: MCP subprocess tests gave up while the server was still starting.
- ``787653f``: a host-services CLI test raised its limit from 5 to 30 seconds.
- ``test_isolated_intake`` gave a healthy PDF 5 seconds and called it timed out.

A limit is either ``HANG_GUARD_SECONDS`` (the test expects to finish) or below one
second (the test expects the limit to run out).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS_ROOT = Path(__file__).resolve().parents[1]

_EXPECTED_TO_RUN_OUT_BELOW = 1
_SAFE_FROM = 30
_POSITIONAL_LIMIT = {"wait": 0, "join": 0, "wait_for": 1, "select": 3}


def _number(node: ast.AST) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    return None


def _called_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        if isinstance(node.func, ast.Name):
            return node.func.id
    return ""


def find_short_hang_limits(source: str) -> list[tuple[int, float]]:
    """Return ``(lineno, seconds)`` for literal limits a slow machine can reach."""
    limits: list[ast.expr] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            name = _called_name(node)
            if name.startswith("assert_"):  # compares a value, waits for nothing
                continue
            limits += [
                kw.value for kw in node.keywords if kw.arg and "timeout" in kw.arg
            ]
            position = _POSITIONAL_LIMIT.get(name)
            if position is not None and len(node.args) > position:
                limits.append(node.args[position])
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            if _called_name(node.left) in {"monotonic", "perf_counter", "time"}:
                limits.append(node.right)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(
                isinstance(target, ast.Name) and "timeout" in target.id.lower()
                for target in targets
            ):
                limits.append(node.value)
    return sorted(
        (limit.lineno, seconds)
        for limit in limits
        if (seconds := _number(limit)) is not None
        and _EXPECTED_TO_RUN_OUT_BELOW <= seconds < _SAFE_FROM
    )


def test_tests_have_no_short_hang_limits() -> None:
    offenders = [
        f"{path.relative_to(TESTS_ROOT)}:{lineno} ({seconds:g}s)"
        for path in sorted(TESTS_ROOT.rglob("*.py"))
        for lineno, seconds in find_short_hang_limits(path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], (
        "Use HANG_GUARD_SECONDS or wait_until() from tests.hang_guard, or a limit "
        "below 1 second when the test expects it to run out: " + ", ".join(offenders)
    )


@pytest.mark.parametrize(
    "source",
    [
        "process.wait(timeout=5)",
        "event.wait(5)",
        "thread.join(10)",
        "await_ = asyncio.wait_for(call, 20)",
        "deadline = time.monotonic() + 5.0",
        "_RESPONSE_TIMEOUT_SECONDS = 5",
        "_RESPONSE_TIMEOUT_SECONDS: float = 5",
        "build_test_settings(pdf_parse_timeout_seconds=3.0)",
        "select.select([stream], [], [], 5)",
    ],
)
def test_guard_reports_each_way_to_write_a_short_limit(source: str) -> None:
    assert len(find_short_hang_limits(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "process.wait(timeout=HANG_GUARD_SECONDS)",
        "event.wait(timeout=0.3)",
        "', '.join(names)",
        "client.assert_called_once_with(timeout=12.5)",
    ],
)
def test_guard_accepts_shared_and_deliberate_limits(source: str) -> None:
    assert find_short_hang_limits(source) == []
