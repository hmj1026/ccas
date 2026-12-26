"""Parser and ingestor decisions read exception types, never message text.

A branch on ``exc.message`` or ``marker in str(exc)`` breaks silently when
wording changes and hides the decision from the type checker. Raise a typed
``ParseError`` or ``FetchError`` subclass (for example ``DueDateNotFoundError``,
``FetchLinkExpiredError``, ``FetchCredentialError``) and catch that instead.
"""

from __future__ import annotations

import ast
from pathlib import Path

import ccas.ingestor
import ccas.parser

_GUARDED_PACKAGES: tuple[tuple[str, Path], ...] = (
    ("ccas.parser", Path(ccas.parser.__file__).parent),
    ("ccas.ingestor", Path(ccas.ingestor.__file__).parent),
)

_STRING_INSPECTION_METHODS = frozenset({"startswith", "endswith", "find", "index"})
_REGEX_INSPECTION_FUNCS = frozenset({"search", "match", "fullmatch"})


def _is_str_of_exc(node: ast.AST, exc_names: set[str]) -> bool:
    """Return True if *node* evaluates ``str(<exc>)`` or a method chain on it."""
    if isinstance(node, ast.Name) and node.id in exc_names:
        return True
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "str"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id in exc_names
    ):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return _is_str_of_exc(node.func.value, exc_names)
    return False


def find_message_text_decisions(source: str) -> list[tuple[int, str]]:
    """Find ``.message`` reads and string-matching branches on caught exceptions."""
    tree = ast.parse(source)
    offenders: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "message":
            offenders.append((node.lineno, ".message read"))

        if not isinstance(node, ast.ExceptHandler) or not node.name:
            continue

        exc_names: set[str] = {node.name}
        str_aliases: set[str] = set()

        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Assign)
                and len(sub.targets) == 1
                and isinstance(sub.targets[0], ast.Name)
                and _is_str_of_exc(sub.value, exc_names)
            ):
                str_aliases.add(sub.targets[0].id)

        watched = exc_names | str_aliases
        for sub in ast.walk(node):
            if isinstance(sub, ast.Compare):
                operands = [sub.left, *sub.comparators]
                if any(_is_str_of_exc(op, watched) for op in operands):
                    # Ignore `exc is None` / `exc is not None` identity checks.
                    if not all(isinstance(op, (ast.Is, ast.IsNot)) for op in sub.ops):
                        offenders.append((sub.lineno, "string comparison on exception"))
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                if sub.func.attr in _STRING_INSPECTION_METHODS and _is_str_of_exc(
                    sub.func.value, watched
                ):
                    offenders.append(
                        (sub.lineno, f".{sub.func.attr}() on exception text")
                    )
                elif (
                    isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "re"
                    and sub.func.attr in _REGEX_INSPECTION_FUNCS
                    and any(_is_str_of_exc(arg, watched) for arg in sub.args)
                ):
                    offenders.append(
                        (sub.lineno, f"re.{sub.func.attr}() on exception text")
                    )

    return sorted(set(offenders))


def test_parser_and_ingestor_never_branch_on_exception_message_text() -> None:
    offenders: list[str] = []
    for pkg_name, root in _GUARDED_PACKAGES:
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root)
            for lineno, reason in find_message_text_decisions(
                path.read_text(encoding="utf-8")
            ):
                offenders.append(f"{pkg_name}/{rel}:{lineno} ({reason})")

    assert offenders == [], (
        "Catch a typed ParseError / FetchError subclass instead of inspecting "
        "exception message text: " + ", ".join(offenders)
    )
