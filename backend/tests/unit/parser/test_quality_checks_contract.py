from __future__ import annotations

import ast
import importlib
from datetime import date
from pathlib import Path

from ccas.parser import banks
from ccas.parser.registry import registry
from ccas.parser.result import (
    ParseResult,
    QualityFinding,
    TransactionItem,
    apply_quality_findings,
)


def test_result_module_does_not_name_registered_bank_codes() -> None:
    for module_name in banks.DISCOVERED_PARSER_MODULES:
        importlib.reload(importlib.import_module(f"ccas.parser.banks.{module_name}"))

    bank_codes = {parser.bank_code.upper() for parser in registry._parsers.values()}
    result_path = Path(__file__).parents[3] / "src/ccas/parser/result.py"
    result_tree = ast.parse(result_path.read_text(encoding="utf-8"))
    string_constants = {
        node.value
        for node in ast.walk(result_tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }

    bank_code_constants = bank_codes & string_constants
    assert not bank_code_constants, (
        "parser/result.py must not contain registered bank code string constants: "
        f"{sorted(bank_code_constants)}"
    )


def test_quality_checks_calls_are_confined_to_intake() -> None:
    ccas_root = Path(__file__).parents[3] / "src/ccas"
    intake_path = ccas_root / "parser/intake.py"
    call_paths: set[Path] = set()

    for path in ccas_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            name = (
                function.attr
                if isinstance(function, ast.Attribute)
                else function.id
                if isinstance(function, ast.Name)
                else None
            )
            if name == "quality_checks":
                call_paths.add(path)

    assert call_paths <= {intake_path}, (
        "quality_checks() may only be called from parser/intake.py: "
        f"{sorted(str(path.relative_to(ccas_root)) for path in call_paths)}"
    )


def test_apply_quality_findings_empty_returns_same_result() -> None:
    result = ParseResult(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=0,
        due_date=date(2026, 4, 15),
        transactions=(),
    )

    assert apply_quality_findings(result, ()) is result


def test_apply_quality_findings_preserves_order_deduplicates_and_splits() -> None:
    result = ParseResult(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=300,
        due_date=date(2026, 4, 15),
        transactions=(
            TransactionItem(
                trans_date=date(2026, 3, 1),
                merchant="商家",
                amount=300,
            ),
        ),
        parse_confidence=0.83,
        review_reasons=("既有原因", "重複原因"),
        non_blocking_review_reasons=("既有非阻擋原因",),
    )
    findings = (
        QualityFinding("阻擋原因", blocking=True),
        QualityFinding("非阻擋原因", blocking=False),
        QualityFinding("重複原因", blocking=True),
        QualityFinding("非阻擋原因", blocking=False),
    )

    updated = apply_quality_findings(result, findings)

    assert updated is not result
    assert updated.needs_review is True
    assert updated.review_reasons == (
        "既有原因",
        "重複原因",
        "阻擋原因",
        "非阻擋原因",
    )
    assert updated.non_blocking_review_reasons == (
        "既有非阻擋原因",
        "非阻擋原因",
    )
    assert updated.parse_confidence == result.parse_confidence
