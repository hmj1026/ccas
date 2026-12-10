"""Tests for the statement page boundary and its source constraints."""

import ast
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from ccas.parser.pages import StatementPages

from .conftest import make_mock_page

BACKEND_ROOT = Path(__file__).resolve().parents[3]


def test_pdfplumber_import_is_confined_to_page_adapter() -> None:
    production_root = BACKEND_ROOT / "src" / "ccas"
    allowed_module = production_root / "parser" / "pages.py"
    violations: list[str] = []

    for source_path in production_root.rglob("*.py"):
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            imported_modules: list[str] = []
            if isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported_modules.append(node.module)
            imports_pdfplumber = any(
                module == "pdfplumber" or module.startswith("pdfplumber.")
                for module in imported_modules
            )
            if imports_pdfplumber:
                if source_path != allowed_module:
                    violations.append(str(source_path.relative_to(production_root)))

    assert violations == []


def test_v1_unit_tests_do_not_patch_pdfplumber_open() -> None:
    parser_tests = BACKEND_ROOT / "tests" / "unit" / "parser"
    violations: list[str] = []

    for source_path in parser_tests.glob("test_*_v1.py"):
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            function_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            if function_name == "patch" and isinstance(node.args[0], ast.Constant):
                if node.args[0].value == "pdfplumber.open":
                    violations.append(f"{source_path.name}:{node.lineno}")

    assert violations == []


def test_statement_pages_are_read_only() -> None:
    pages = StatementPages((), "statement.pdf")

    assert len(pages) == 0
    assert pages.source_name == "statement.pdf"
    with pytest.raises(FrozenInstanceError):
        pages.source_name = "changed.pdf"  # type: ignore[misc]


def test_mock_page_only_exposes_statement_page_protocol() -> None:
    page = make_mock_page("fixture text")

    assert page.text() == "fixture text"
    assert not hasattr(page, "extract_text")
    assert not hasattr(page, "extract_tables")
    assert not hasattr(page, "extract_words")
