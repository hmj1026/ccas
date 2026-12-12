"""Tests may not add imports of private names from bank parser modules.

A test that imports `_extract_...` from `ccas.parser.banks.<bank>_v1` pins the
parser's internals: it fails when only the internals change and can pass while
`parse()` is broken. The imports that already exist are listed in
`private_bank_import_baseline.txt`; that list may only shrink.
"""

from __future__ import annotations

import ast
from pathlib import Path

_TESTS_DIR = Path(__file__).parents[2]
_BASELINE = Path(__file__).with_name("private_bank_import_baseline.txt")
_BANKS_PACKAGE = "ccas.parser.banks"


def _private_bank_imports(source: str) -> set[str]:
    """Return `module.name` for each private name imported from a bank module."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ImportFrom) or node.module is None:
            continue
        if not (node.module + ".").startswith(_BANKS_PACKAGE + "."):
            continue
        for alias in node.names:
            if alias.name.startswith("_") and not alias.name.startswith("__"):
                found.add(f"{node.module}.{alias.name}")
    return found


def _current_entries() -> set[str]:
    entries: set[str] = set()
    for path in sorted(_TESTS_DIR.rglob("*.py")):
        relative = path.relative_to(_TESTS_DIR).as_posix()
        for name in _private_bank_imports(path.read_text("utf-8")):
            entries.add(f"{relative} {name}")
    return entries


def _baseline_entries() -> set[str]:
    lines = _BASELINE.read_text("utf-8").splitlines()
    return {line for line in lines if line and not line.startswith("#")}


def test_no_test_adds_a_private_import_from_a_bank_parser() -> None:
    added = sorted(_current_entries() - _baseline_entries())
    assert not added, (
        "Tests import private names from bank parser modules:\n  "
        + "\n  ".join(added)
        + "\nFix: assert on the public parse result instead. Build pages with"
        " `make_mock_page` and call `parse_fixture_result(parser, pages)` or"
        " `parse_fixture_text(parser, text)` from"
        " backend/tests/unit/parser/conftest.py, then check"
        " `ParseResult.transactions` / `review_reasons`."
        " Do not add the import to private_bank_import_baseline.txt."
    )


def test_baseline_lists_only_imports_that_still_exist() -> None:
    removed = sorted(_baseline_entries() - _current_entries())
    assert not removed, (
        "These private imports are gone; delete their lines from"
        f" {_BASELINE.name} so they cannot come back:\n  " + "\n  ".join(removed)
    )


def test_guard_sees_nested_and_multi_name_imports() -> None:
    source = (
        "def test_x():\n"
        "    from ccas.parser.banks.fubon_v1 import (\n"
        "        FubonV1Parser,\n"
        "        _extract_transactions_text,\n"
        "    )\n"
        "from ccas.parser.banks import _shared\n"
        "from ccas.parser.banks_other import _ignored\n"
        "from ccas.parser.registry import _ParserRegistry\n"
    )
    assert _private_bank_imports(source) == {
        "ccas.parser.banks.fubon_v1._extract_transactions_text",
        "ccas.parser.banks._shared",
    }
