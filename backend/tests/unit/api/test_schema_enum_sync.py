"""API / Service Literal 與 storage StrEnum 的 SSOT 同步測試。

pyright 不接受動態建構的 ``Literal``，因此所有跨層共用的領域 Literal 集中於
``ccas.shared.schema_literals`` 並由 ``api.schemas`` 與 ``services.schemas``
共用。本測試保證：

1. 每個共用 Literal 的值集合與對應 StrEnum / ``STAGE_ORDER`` 完全一致，
   防止再度漂移（如 ``decrypt_failed`` / ``manual_review_needed`` 曾缺漏）。
2. ``api/schemas.py`` 與 ``services/schemas.py`` 不得再手寫重複的 inline
   ``Literal[...]`` 複本（須直接從 ``ccas.shared.schema_literals`` 匯入）。
"""

import ast
from enum import StrEnum
from pathlib import Path
from typing import get_args

import pytest

from ccas.api import schemas
from ccas.pipeline.orchestrator import STAGE_ORDER
from ccas.shared import schema_literals
from ccas.storage import models

SRC_ROOT = Path(__file__).resolve().parents[3] / "src" / "ccas"

_API_LITERAL_ENUM_PAIRS: list[tuple[str, object, type[StrEnum]]] = [
    (
        "StagedAttachmentStatusLiteral",
        schema_literals.StagedAttachmentStatusLiteral,
        models.StagedAttachmentStatus,
    ),
    (
        "PipelineRunStatusLiteral",
        schema_literals.PipelineRunStatusLiteral,
        models.PipelineRunStatus,
    ),
    ("PatternTypeLiteral", schema_literals.PatternTypeLiteral, models.PatternType),
    (
        "ReminderChannelLiteral",
        schema_literals.ReminderChannelLiteral,
        models.ReminderChannel,
    ),
    ("BudgetScopeLiteral", schema_literals.BudgetScopeLiteral, models.BudgetScope),
]

LITERAL_ENUM_PAIRS = [
    *_API_LITERAL_ENUM_PAIRS,
    (
        "InvestmentStatementStatusLiteral",
        schema_literals.InvestmentStatementStatusLiteral,
        models.InvestmentStatementStatus,
    ),
    (
        "InvestmentErrorCodeLiteral",
        schema_literals.InvestmentErrorCodeLiteral,
        models.InvestmentErrorCode,
    ),
]

_CANONICAL_DOMAIN_SETS: tuple[tuple[str, frozenset[str]], ...] = (
    *(
        (name, frozenset(member.value for member in enum_cls))
        for name, _, enum_cls in LITERAL_ENUM_PAIRS
    ),
    ("PipelineStageLiteral", frozenset(STAGE_ORDER)),
)


def find_duplicate_domain_literals(source: str) -> list[tuple[int, str]]:
    """Find inline ``Literal[...]`` expressions duplicating a shared domain enum."""
    tree = ast.parse(source)
    offenders: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Subscript):
            continue
        is_literal = (
            isinstance(node.value, ast.Name) and node.value.id == "Literal"
        ) or (isinstance(node.value, ast.Attribute) and node.value.attr == "Literal")
        if not is_literal:
            continue
        elts = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        if not all(
            isinstance(elt, ast.Constant) and isinstance(elt.value, str) for elt in elts
        ):
            continue
        values = frozenset(
            elt.value
            for elt in elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        )
        for canonical_name, canonical_values in _CANONICAL_DOMAIN_SETS:
            if len(values) >= 2 and values <= canonical_values:
                offenders.append(
                    (
                        node.lineno,
                        f"inline Literal duplicates {canonical_name}; import from "
                        "ccas.shared.schema_literals",
                    )
                )
    return sorted(set(offenders))


@pytest.mark.parametrize(
    ("name", "literal", "enum_cls"),
    LITERAL_ENUM_PAIRS,
    ids=[name for name, _, _ in LITERAL_ENUM_PAIRS],
)
async def test_literal_values_match_strenum(
    name: str, literal: object, enum_cls: type[StrEnum]
):
    literal_values = get_args(literal)
    enum_values = [member.value for member in enum_cls]
    assert len(literal_values) == len(set(literal_values)), (
        f"{name} contains duplicate values"
    )
    assert set(literal_values) == set(enum_values), (
        f"{name} out of sync with {enum_cls.__name__}: "
        f"literal-only={set(literal_values) - set(enum_values)}, "
        f"enum-only={set(enum_values) - set(literal_values)}"
    )


def test_api_literal_reexports() -> None:
    for name, literal, _ in _API_LITERAL_ENUM_PAIRS:
        assert getattr(schemas, name) is literal


async def test_staged_attachment_status_has_all_ten_values():
    assert {member.value for member in models.StagedAttachmentStatus} == {
        "staged",
        "decrypted",
        "decrypt_failed",
        "parsed",
        "parse_skipped",
        "parse_failed",
        "manual_review_needed",
        "failed",
        "fetch_expired",
        "fetch_credentials_missing",
    }


async def test_pipeline_stage_literal_matches_orchestrator_stage_order():
    """R18：共用 PipelineStageLiteral 須與 orchestrator.STAGE_ORDER 同步。"""
    literal_values = get_args(schema_literals.PipelineStageLiteral)
    assert set(literal_values) == set(STAGE_ORDER), (
        "PipelineStageLiteral 與 orchestrator.STAGE_ORDER 不同步："
        f"literal-only={set(literal_values) - set(STAGE_ORDER)}, "
        f"order-only={set(STAGE_ORDER) - set(literal_values)}"
    )
    assert schemas.PipelineStageLiteral is schema_literals.PipelineStageLiteral


def test_schema_modules_do_not_duplicate_shared_domain_literals() -> None:
    """api/schemas.py 與 services/schemas.py 不得再手寫重複的領域 Literal。"""
    offenders: list[str] = []
    for rel in (Path("api/schemas.py"), Path("services/schemas.py")):
        for lineno, reason in find_duplicate_domain_literals(
            (SRC_ROOT / rel).read_text(encoding="utf-8")
        ):
            offenders.append(f"{rel}:{lineno} ({reason})")

    assert offenders == [], (
        "Import domain Literals from ccas.shared.schema_literals instead of "
        "duplicating them inline: " + "; ".join(offenders)
    )


def test_shared_literal_exports() -> None:
    for name, _, _ in LITERAL_ENUM_PAIRS:
        assert name in schema_literals.__all__
