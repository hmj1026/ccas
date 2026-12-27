"""Verify backend and frontend ReDoS regex heuristics stay byte-for-byte in sync.

``backend/src/ccas/api/schemas.py`` (``_NESTED_QUANTIFIER_RE``) and
``frontend/src/pages/settings-rules.tsx`` (``detectComplexRegex``) both declare
the same complex-regex warning/rejection pattern and carry comments requiring
them to stay identical. This standalone check runs in both ``pre-push`` and CI
``scripts-checks`` so any single-sided edit fails immediately.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_SCHEMAS = REPO_ROOT / "backend" / "src" / "ccas" / "api" / "schemas.py"
FRONTEND_RULES_PAGE = (
    REPO_ROOT / "frontend" / "src" / "pages" / "settings-rules.tsx"
)


def extract_backend_redos_regex(source: str) -> str:
    """Extract the pattern string compiled into ``_NESTED_QUANTIFIER_RE``."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(t, ast.Name) and t.id == "_NESTED_QUANTIFIER_RE"
            for t in node.targets
        ):
            continue
        if (
            isinstance(node.value, ast.Call)
            and node.value.args
            and isinstance(node.value.args[0], ast.Constant)
            and isinstance(node.value.args[0].value, str)
        ):
            return node.value.args[0].value
    raise AssertionError(
        "Could not find _NESTED_QUANTIFIER_RE = re.compile(<str>) in "
        "backend/src/ccas/api/schemas.py"
    )


def extract_frontend_redos_regex(source: str) -> str:
    """Extract the JS regex literal inside ``detectComplexRegex``."""
    fn_match = re.search(
        r"function\s+detectComplexRegex\b[^\n]*\n(?P<body>.*?\n\})",
        source,
        re.DOTALL,
    )
    if fn_match is None:
        raise AssertionError(
            "Could not find detectComplexRegex() in "
            "frontend/src/pages/settings-rules.tsx"
        )
    regex_match = re.search(
        r"return\s+/(?P<pattern>(?:\\.|[^/\n])+)/[a-z]*\.test\(",
        fn_match.group("body"),
    )
    if regex_match is None:
        raise AssertionError(
            "Could not find regex literal in detectComplexRegex() in "
            "frontend/src/pages/settings-rules.tsx"
        )
    return regex_match.group("pattern")


class TestRedosRegexSync(unittest.TestCase):
    def test_backend_and_frontend_redos_regex_match(self) -> None:
        backend_pattern = extract_backend_redos_regex(
            BACKEND_SCHEMAS.read_text(encoding="utf-8")
        )
        frontend_pattern = extract_frontend_redos_regex(
            FRONTEND_RULES_PAGE.read_text(encoding="utf-8")
        )
        self.assertEqual(
            backend_pattern,
            frontend_pattern,
            "ReDoS complex-regex heuristic drifted between "
            "backend/src/ccas/api/schemas.py (_NESTED_QUANTIFIER_RE) and "
            "frontend/src/pages/settings-rules.tsx (detectComplexRegex). "
            "Update both sides together.",
        )

    def test_drift_is_detected(self) -> None:
        backend_source = BACKEND_SCHEMAS.read_text(encoding="utf-8")
        frontend_source = FRONTEND_RULES_PAGE.read_text(encoding="utf-8")
        drifted_frontend = frontend_source.replace(
            r"\{\d+,?\d*\}",
            r"\{\d+,\}",
            1,
        )
        self.assertNotEqual(
            extract_backend_redos_regex(backend_source),
            extract_frontend_redos_regex(drifted_frontend),
        )


if __name__ == "__main__":
    unittest.main()
