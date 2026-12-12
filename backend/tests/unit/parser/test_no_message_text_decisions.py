"""Parser decisions read exception types, never exception message text.

A branch on ``exc.message`` breaks silently when the wording changes and hides
the decision from the type checker. Raise a typed ``ParseError`` subclass
(for example ``DueDateNotFoundError``) and catch that instead.
"""

from __future__ import annotations

import re
from pathlib import Path

import ccas.parser

_PARSER_ROOT = Path(ccas.parser.__file__).parent
_MESSAGE_READ = re.compile(r"\.message\b")


def test_parser_package_never_reads_exception_message_text() -> None:
    offenders = [
        f"{path.relative_to(_PARSER_ROOT)}:{number}"
        for path in sorted(_PARSER_ROOT.rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _MESSAGE_READ.search(line)
    ]

    assert offenders == [], (
        "Catch a typed ParseError subclass instead of reading .message: "
        + ", ".join(offenders)
    )
