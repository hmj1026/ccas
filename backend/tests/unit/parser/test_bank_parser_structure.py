from __future__ import annotations

import ast
import io
import tokenize
from collections import defaultdict
from pathlib import Path

from ccas.parser.bill_summary import RE_BILLING_MONTH, RE_ROC_BILLING_MONTH
from ccas.parser.refund_utils import (
    GENERAL_REFUND_KEYWORDS,
    SINOPAC_EXTRA_REFUND_KEYWORDS,
    UBOT_CASHBACK_KEYWORDS,
)

_PARSER_DIR = Path(__file__).parents[3] / "src/ccas/parser"
_BANKS_DIR = _PARSER_DIR / "banks"

_FORBIDDEN_FUNCTIONS = {
    "_parse_date",
    "_parse_mmdd",
    "_parse_mmdd_loose",
    "_extract_transactions_table",
}
_REFUND_KEYWORDS = frozenset(
    (
        *GENERAL_REFUND_KEYWORDS,
        *SINOPAC_EXTRA_REFUND_KEYWORDS,
        *UBOT_CASHBACK_KEYWORDS,
    )
)


def _function_nodes(module: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        node
        for node in ast.walk(module)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _normalized_function_source(
    source: str, node: ast.FunctionDef | ast.AsyncFunctionDef
) -> str:
    """Normalize source text after removing comments and a leading docstring."""
    segment = ast.get_source_segment(source, node)
    assert segment is not None
    lines = segment.splitlines()
    parsed = ast.parse(segment)
    parsed_function = parsed.body[0]
    assert isinstance(parsed_function, (ast.FunctionDef, ast.AsyncFunctionDef))
    if (
        parsed_function.body
        and isinstance(parsed_function.body[0], ast.Expr)
        and isinstance(parsed_function.body[0].value, ast.Constant)
        and isinstance(parsed_function.body[0].value.value, str)
    ):
        docstring = parsed_function.body[0]
        del lines[docstring.lineno - 1 : docstring.end_lineno]

    for comment in tokenize.generate_tokens(io.StringIO("\n".join(lines)).readline):
        if comment.type != tokenize.COMMENT:
            continue
        line = lines[comment.start[0] - 1]
        lines[comment.start[0] - 1] = line[: comment.start[1]]

    return "\n".join(line.strip() for line in lines if line.strip())


def _duplicate_function_bodies() -> list[str]:
    definitions: dict[str, dict[str, list[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for path in sorted(_BANKS_DIR.glob("*_v1.py")):
        source = path.read_text()
        module = ast.parse(source, filename=str(path))
        for node in _function_nodes(module):
            definitions[node.name][_normalized_function_source(source, node)].append(
                f"{path.name}:{node.lineno}"
            )

    duplicates = []
    for function_name, bodies in definitions.items():
        for locations in bodies.values():
            if len(locations) > 1:
                duplicates.append(f"{function_name}: {', '.join(locations)}")
    return sorted(duplicates)


def test_bank_parsers_have_no_duplicate_function_bodies() -> None:
    duplicates = _duplicate_function_bodies()
    assert not duplicates, "Duplicate bank parser function bodies:\n" + "\n".join(
        duplicates
    )


def test_bank_parsers_do_not_define_removed_shared_helpers() -> None:
    violations = []
    for path in sorted(_BANKS_DIR.glob("*_v1.py")):
        module = ast.parse(path.read_text(), filename=str(path))
        for node in _function_nodes(module):
            if node.name in _FORBIDDEN_FUNCTIONS:
                violations.append(f"{path.name}:{node.lineno}: {node.name}")
    assert not violations, "Bank parsers define removed helpers:\n" + "\n".join(
        violations
    )


def _refund_keyword_literal_violations(source: str, filename: str) -> list[str]:
    module = ast.parse(source, filename=filename)
    violations: set[str] = set()
    for node in ast.walk(module):
        is_container = isinstance(node, (ast.Tuple, ast.List, ast.Set))
        is_set_call = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"frozenset", "set"}
        )
        if not (is_container or is_set_call):
            continue
        words = [
            value.value
            for value in ast.walk(node)
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        ]
        lineno = getattr(node, "lineno", None)
        if (
            isinstance(lineno, int)
            and sum(word in _REFUND_KEYWORDS for word in words) >= 2
        ):
            violations.add(f"{filename}:{lineno}")
    return sorted(violations)


def test_refund_keyword_tuple_literals_live_only_in_refund_utils() -> None:
    violations = []
    for path in sorted(_PARSER_DIR.rglob("*.py")):
        if path.name == "refund_utils.py":
            continue
        violations.extend(
            _refund_keyword_literal_violations(path.read_text(), path.name)
        )
    assert not violations, (
        "Refund keyword literals found outside refund_utils.py:\n"
        + "\n".join(violations)
    )


def test_refund_keyword_guard_detects_a_cloned_keyword_frozenset() -> None:
    keywords = tuple(_REFUND_KEYWORDS)
    literal = ", ".join(repr(keyword) for keyword in keywords[:2])
    source = f"REFUND_KEYWORDS = frozenset({{{literal}}})\n"

    assert _refund_keyword_literal_violations(source, "copied_keywords.py") == [
        "copied_keywords.py:1"
    ]


def test_bank_parsers_do_not_import_other_bank_v1_modules() -> None:
    bank_modules = {path.stem for path in _BANKS_DIR.glob("*_v1.py")}
    violations = []
    for path in sorted(_BANKS_DIR.glob("*_v1.py")):
        module = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(module):
            if not isinstance(node, ast.ImportFrom) or node.module is None:
                continue
            imported_module = node.module.rsplit(".", 1)[-1]
            if imported_module in bank_modules and imported_module != path.stem:
                violations.append(
                    f"{path.name}:{node.lineno}: imports {imported_module}"
                )
    assert not violations, "Cross-bank imports found:\n" + "\n".join(violations)


def _bank_import_violations(source: str, name: str) -> list[int]:
    tree = ast.parse(source)
    modules = {"dataclasses", "copy"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(
                alias.asname
                for alias in node.names
                if alias.name in {"dataclasses", "copy"} and alias.asname
            )

    type_only = {
        child
        for guard in ast.walk(tree)
        if isinstance(guard, ast.If)
        and ast.unparse(guard.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}
        for statement in guard.body
        for child in ast.walk(statement)
    }
    violations = []
    for node in ast.walk(tree):
        if name == "ParseResult" and node in type_only:
            continue
        if isinstance(node, ast.ImportFrom):
            if name == "replace" and node.module not in {"dataclasses", "copy"}:
                continue
            if any(alias.name == name for alias in node.names):
                violations.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == name:
            if name == "ParseResult" or ast.unparse(node.value) in modules:
                violations.append(node.lineno)
    return violations


def _bank_import_locations(name: str) -> list[str]:
    return [
        f"{path.name}:{line}"
        for path in sorted(_BANKS_DIR.rglob("*.py"))
        for line in _bank_import_violations(path.read_text(), name)
    ]


def test_banks_do_not_import_replace() -> None:
    assert not _bank_import_locations("replace")


def test_banks_import_parse_result_only_for_type_checking() -> None:
    assert not _bank_import_locations("ParseResult")


def test_bank_date_replace_is_allowed() -> None:
    assert not _bank_import_violations("some_date.replace(day=28)", "replace")


def test_banks_do_not_redefine_billing_month_patterns() -> None:
    patterns = {RE_BILLING_MONTH.pattern, RE_ROC_BILLING_MONTH.pattern}
    violations = [
        f"{path.name}:{node.lineno}"
        for path in sorted(_BANKS_DIR.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Constant) and node.value in patterns
    ]
    assert not violations
