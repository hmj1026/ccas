"""Shared query filters for pipeline stages.

原 ``ccas.pipeline.filters``；P3-1 移至 shared 層（依賴方向 shared→storage）
以解除 stage→pipeline 的向上相依。``ccas.pipeline.filters`` 仍 re-export
本模組符號維持相容。

Applies ``PipelineOptions`` bank_code and date range filters
to ``StagedAttachment`` queries used by decrypt and parse stages.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Select

from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.models import StagedAttachment

__all__ = ["apply_pipeline_filters"]


def apply_pipeline_filters(
    stmt: Select[StagedAttachment],
    options: PipelineOptions | None,
) -> Select[StagedAttachment]:
    """Apply bank_code and date_range filters to a StagedAttachment query.

    Args:
        stmt: Existing SQLAlchemy select statement.
        options: Pipeline options (None means no filtering).

    Returns:
        Filtered select statement.
    """
    if options is None:
        return stmt

    if options.bank_code is not None:
        stmt = stmt.where(StagedAttachment.bank_code == options.bank_code)

    if options.attachment_id is not None:
        stmt = stmt.where(StagedAttachment.id == options.attachment_id)

    dr = options.date_range()
    if dr is not None:
        start, end = dr
        start_dt = datetime(start.year, start.month, start.day)
        end_dt = datetime(end.year, end.month, end.day)
        stmt = stmt.where(
            StagedAttachment.message_date >= start_dt,
            StagedAttachment.message_date < end_dt,
        )

    return stmt
