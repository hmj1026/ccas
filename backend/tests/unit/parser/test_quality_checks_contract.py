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
    assess_parse_result,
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


def test_quality_checks_are_confined_to_candidate_gate() -> None:
    ccas_root = Path(__file__).parents[3] / "src/ccas"
    gate_path = ccas_root / "parser/candidate_gate.py"
    call_paths: set[Path] = set()

    for path in ccas_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "quality_checks":
                call_paths.add(path)

    assert call_paths == {gate_path}, (
        "quality_checks() may only be called from parser/candidate_gate.py: "
        f"{sorted(str(path.relative_to(ccas_root)) for path in call_paths)}"
    )


def test_no_findings_leave_a_clean_result_without_review() -> None:
    result = ParseResult(
        bank_code="CTBC",
        billing_month="2026-03",
        total_amount=0,
        due_date=date(2026, 4, 15),
        transactions=(),
    )

    assessed = assess_parse_result(result, method="rules", bank_checks=lambda _: ())

    assert assessed.result.findings == ()
    assert assessed.result.needs_review is False
    assert assessed.acceptable is True


def test_findings_keep_order_deduplicate_and_carry_their_blocking_flag() -> None:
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
        findings=(
            QualityFinding("既有原因", blocking=True),
            QualityFinding("重複原因", blocking=False),
            QualityFinding("既有非阻擋原因", blocking=False),
        ),
    )
    findings = (
        QualityFinding("阻擋原因", blocking=True),
        QualityFinding("非阻擋原因", blocking=False),
        QualityFinding("重複原因", blocking=True),
        QualityFinding("非阻擋原因", blocking=False),
    )

    assessed = assess_parse_result(
        result, method="rules", bank_checks=lambda _: findings
    ).result

    assert assessed.needs_review is True
    assert assessed.review_reasons[:5] == (
        "既有原因",
        "重複原因",
        "既有非阻擋原因",
        "阻擋原因",
        "非阻擋原因",
    )
    advisory = tuple(f.reason for f in assessed.findings if not f.blocking)
    assert advisory[:2] == ("既有非阻擋原因", "非阻擋原因")
