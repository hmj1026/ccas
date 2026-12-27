"""Shared domain ``Literal`` type aliases for API and Agent service schemas.

Pyright rejects dynamically constructed ``Literal`` types, so these explicit
declarations live in one place and are verified against ``ccas.storage.models``
``StrEnum`` values and ``ccas.pipeline.orchestrator.STAGE_ORDER`` by
``backend/tests/unit/api/test_schema_enum_sync.py``.
"""

from __future__ import annotations

from typing import Literal

StagedAttachmentStatusLiteral = Literal[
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
]

PipelineRunStatusLiteral = Literal[
    "queued", "running", "succeeded", "failed", "cancelled"
]

PipelineStageLiteral = Literal["ingest", "decrypt", "parse", "classify", "notify"]

PatternTypeLiteral = Literal["keyword", "exact", "regex"]

ReminderChannelLiteral = Literal["telegram", "ui_banner", "both", "none"]

BudgetScopeLiteral = Literal["monthly_total", "monthly_category", "monthly_bank"]

__all__ = [
    "BudgetScopeLiteral",
    "PatternTypeLiteral",
    "PipelineRunStatusLiteral",
    "PipelineStageLiteral",
    "ReminderChannelLiteral",
    "StagedAttachmentStatusLiteral",
]
