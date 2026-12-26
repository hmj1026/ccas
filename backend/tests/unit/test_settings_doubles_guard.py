"""AST guard forbidding unspec'd ``MagicMock`` doubles for ``Settings`` in tests.

Unspec'd ``MagicMock()`` Settings doubles silently fabricate missing attributes
and drift from ``ccas.config.Settings``. Past incidents:
- ``5aecee9``: an e2e ``MagicMock`` failed in CI when ``run_ingestion_job``
  compared ``ingest_lookback_days`` against an int.
- ``25a61c9``: ``tests/integration/decryptor/test_job.py`` stubbed only
  ``get_pdf_password`` on ``MagicMock()``, forcing a production-code fallback
  in ``ccas.storage.bank_credentials.resolve_pdf_passwords``.

Construct a real ``Settings`` instance via ``tests.conftest.build_test_settings``
(or ``ingestion_settings_factory`` / ``Settings(_env_file=None, ...)``), or pass
``spec=Settings`` / ``spec_set=Settings`` when a mock is genuinely required.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS_ROOT = Path(__file__).resolve().parents[1]

_MOCK_CALL_NAMES = frozenset({"MagicMock", "Mock"})
_SPEC_KEYWORDS = frozenset({"spec", "spec_set"})


def _is_unspecd_mock_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func_name = (
        node.func.id
        if isinstance(node.func, ast.Name)
        else node.func.attr
        if isinstance(node.func, ast.Attribute)
        else ""
    )
    if func_name not in _MOCK_CALL_NAMES:
        return False
    return not any(kw.arg in _SPEC_KEYWORDS for kw in node.keywords)


def _target_is_settings_var(target: ast.AST) -> bool:
    return isinstance(target, ast.Name) and "settings" in target.id.lower()


def _is_get_settings_return_value_attr(target: ast.AST) -> str | None:
    """Detect ``mock_get_settings.return_value.<attr> = ...`` mutations."""
    node = target
    while isinstance(node, ast.Attribute):
        parent = node.value
        if (
            isinstance(parent, ast.Attribute)
            and parent.attr == "return_value"
            and isinstance(parent.value, ast.Name)
            and "get_settings" in parent.value.id.lower()
        ):
            return f"{parent.value.id}.return_value.{node.attr}"
        node = parent
    return None


def find_unspecd_settings_mocks(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, detail)`` for unspec'd ``MagicMock`` Settings doubles."""
    tree = ast.parse(source)
    offenders: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if _is_unspecd_mock_call(node.value):
                for target in node.targets:
                    if _target_is_settings_var(target) and isinstance(target, ast.Name):
                        offenders.append((node.lineno, f"{target.id} = MagicMock()"))
            for target in node.targets:
                attr_path = _is_get_settings_return_value_attr(target)
                if attr_path is not None:
                    offenders.append((node.lineno, f"{attr_path} = ..."))
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and _is_unspecd_mock_call(node.value)
            and _target_is_settings_var(node.target)
            and isinstance(node.target, ast.Name)
        ):
            offenders.append((node.lineno, f"{node.target.id} = MagicMock()"))

    return sorted(set(offenders))


def test_tests_do_not_use_unspecd_magicmock_for_settings() -> None:
    """Tests must construct real Settings instead of unspec'd MagicMock()."""
    offenders: list[str] = []
    for path in sorted(TESTS_ROOT.rglob("*.py")):
        if path == Path(__file__).resolve():
            continue
        rel = path.relative_to(TESTS_ROOT)
        for lineno, detail in find_unspecd_settings_mocks(
            path.read_text(encoding="utf-8")
        ):
            offenders.append(f"{rel}:{lineno} ({detail})")

    assert offenders == [], (
        "Use tests.conftest.build_test_settings() / ingestion_settings_factory "
        "or Settings(_env_file=None, ...) instead of unspec'd MagicMock() for "
        "Settings: " + ", ".join(offenders)
    )
