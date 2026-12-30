"""Fail a test when production code writes shared rows without the write lock.

``bills``, ``transactions`` and ``staged_attachments`` are written by the
pipeline and by user actions in different processes. Production code must write
them inside ``ccas.storage.write_transaction`` (ADR-0008). Tests write set-up
rows directly, so the writer is the nearest frame that belongs to either
``src/ccas`` or ``tests``.

Blind spots, so a green run does not prove these paths:

- code run in a child process (a CLI command started with ``subprocess``);
- a flush whose nearest frame is a test wrapper around ``session.commit``,
  which counts as the test's own write;
- ``backend/scripts``, whose writes are attributed to the calling test.
"""

import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import greenlet
from sqlalchemy import event
from sqlalchemy.engine import Engine

from ccas.storage.write_transaction import WRITE_TRANSACTION_MARK

_BACKEND = Path(__file__).resolve().parents[1]
_SRC = f"{_BACKEND}/src/ccas/"
_TESTS = f"{_BACKEND}/tests/"
_GUARDED_WRITE = re.compile(
    r"^\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)"
    r'\s+"?(?:bills|transactions|staged_attachments)\b',
    re.IGNORECASE,
)

_violations: list[str] = []


class UnguardedWriteError(AssertionError):
    """Production code wrote a shared row outside ``write_transaction``."""


def _production_writer() -> str | None:
    """``file:line (function)`` when production code issues the statement."""
    current = greenlet.getcurrent()
    frame = sys._getframe()
    while True:
        while frame is not None:
            code = frame.f_code
            if code.co_filename.startswith(_SRC):
                path = code.co_filename.removeprefix(_SRC)
                return f"ccas/{path}:{frame.f_lineno} ({code.co_name})"
            if code.co_filename.startswith(_TESTS) and code.co_filename != __file__:
                return None
            frame = frame.f_back
        current = current.parent
        if current is None:
            return None
        frame = current.gr_frame


def _check(conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    if not _GUARDED_WRITE.match(statement) or conn.info.get(WRITE_TRANSACTION_MARK):
        return
    writer = _production_writer()
    if writer is None:
        return
    message = (
        f"{writer} runs '{' '.join(statement.split())[:60]}' outside "
        "ccas.storage.write_transaction. Load, check and write inside "
        "`async with write_transaction(session):`."
    )
    _violations.append(message)
    raise UnguardedWriteError(message)


def install() -> None:
    event.listen(Engine, "before_cursor_execute", _check)


@contextmanager
def fail_on_unguarded_writes() -> Iterator[None]:
    """Fail even when the code under test caught ``UnguardedWriteError``."""
    _violations.clear()
    yield
    found = list(_violations)
    _violations.clear()
    assert found == [], "\n".join(found)


@contextmanager
def expect_unguarded_write() -> Iterator[list[str]]:
    """For the test of this guard: collect the violations and forget them."""
    found: list[str] = []
    try:
        yield found
    finally:
        found.extend(_violations)
        _violations.clear()
