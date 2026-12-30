"""Pipeline execution options（跨層共用值物件）。

原 ``ccas.pipeline.options``；P3-1 移至 shared 層以解除 stage→pipeline 的
向上相依。``ccas.pipeline.options`` 仍 re-export 本模組符號維持相容。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta

__all__ = ["PipelineOptions"]


@dataclass(frozen=True)
class PipelineOptions:
    """Pipeline 執行參數。

    所有欄位皆有預設值，無參數建構等同預設行為（完整去重、全部銀行）。

    Attributes:
        force: 是否繞過去重強制重新處理。
        bank_code: 僅處理指定銀行（None 表示全部）。
        year: 篩選年份。
        month: 篩選月份（1-12）。
        from_stage: 從指定階段開始執行（None 表示從頭）。
        to_stage: 執行到指定階段停止（None 表示到最後）。
    """

    force: bool = False
    bank_code: str | None = None
    year: int | None = None
    month: int | None = None
    from_stage: str | None = None
    to_stage: str | None = None
    # 僅處理這一筆帳單附件（單筆重試）；只由 staged-attachments API 設定
    attachment_id: int | None = None

    def __post_init__(self) -> None:
        if self.attachment_id is not None and self.attachment_id < 1:
            raise ValueError("attachment_id must be positive")
        if self.month is not None and not (1 <= self.month <= 12):
            raise ValueError(f"month must be 1-12, got {self.month}")
        if self.year is not None and not (2000 <= self.year <= 2099):
            raise ValueError(f"year must be 2000-2099, got {self.year}")

    def date_range(self) -> tuple[date, date] | None:
        """Return (start_inclusive, end_exclusive) date boundaries.

        When only ``month`` is set, defaults ``year`` to the current year.

        Returns:
            ``(first_day, first_day_after)`` or ``None`` if no date filtering.
        """
        effective_year = self.year
        effective_month = self.month

        if effective_year is None and effective_month is None:
            return None

        if effective_month is not None and effective_year is None:
            effective_year = date.today().year

        if effective_month is not None:
            if effective_year is None:
                raise ValueError("effective_year must not be None when month is set")
            start = date(effective_year, effective_month, 1)
            if effective_month == 12:
                end = date(effective_year + 1, 1, 1)
            else:
                end = date(effective_year, effective_month + 1, 1)
            return (start, end)

        # Year only
        if effective_year is None:
            raise ValueError("effective_year must not be None for year-only filter")
        return (date(effective_year, 1, 1), date(effective_year + 1, 1, 1))

    def gmail_date_filter(
        self,
        *,
        lookback_days: int,
        today: date | None = None,
    ) -> str:
        """根據 year/month 或匯入回溯期產生 Gmail 查詢日期篩選子句。

        Gmail query syntax:
        - ``after:YYYY/MM/DD`` (exclusive)
        - ``before:YYYY/MM/DD`` (exclusive)

        Unscoped runs use ``lookback_days``; zero disables date filtering.
        ``today`` is injectable to keep the lookback boundary deterministic.

        Returns:
            Gmail date filter clause, or empty string if date filtering is disabled.
        """
        if lookback_days < 0:
            raise ValueError("INGEST_LOOKBACK_DAYS must be greater than or equal to 0")

        dr = self.date_range()
        if dr is None:
            if lookback_days == 0:
                return ""
            cutoff = (today or date.today()) - timedelta(days=lookback_days)
            return f"after:{cutoff.year}/{cutoff.month:02d}/{cutoff.day:02d}"

        start, end = dr
        # Gmail after: is exclusive, so use day before start
        after_date = start - timedelta(days=1)
        return (
            f"after:{after_date.year}/{after_date.month:02d}/"
            f"{after_date.day:02d} "
            f"before:{end.year}/{end.month:02d}/"
            f"{end.day:02d}"
        )

    def to_dict(self) -> dict[str, object]:
        """Serialize to dict for RQ job kwargs."""
        params: dict[str, object] = {
            "force": self.force,
            "bank_code": self.bank_code,
            "year": self.year,
            "month": self.month,
            "from_stage": self.from_stage,
            "to_stage": self.to_stage,
        }
        if self.attachment_id is not None:
            params["attachment_id"] = self.attachment_id
        return params

    @classmethod
    def from_dict(cls, data: Mapping[str, object] | None) -> PipelineOptions:
        """Deserialize from dict (e.g. from RQ job kwargs)."""
        if not data:
            return cls()
        return cls(
            attachment_id=data.get("attachment_id"),  # type: ignore[arg-type]
            force=bool(data.get("force", False)),
            bank_code=data.get("bank_code"),  # type: ignore[arg-type]
            year=data.get("year"),  # type: ignore[arg-type]
            month=data.get("month"),  # type: ignore[arg-type]
            from_stage=data.get("from_stage"),  # type: ignore[arg-type]
            to_stage=data.get("to_stage"),  # type: ignore[arg-type]
        )
