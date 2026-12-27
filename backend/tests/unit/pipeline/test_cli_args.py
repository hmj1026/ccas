"""CLI argument parsing tests for pipeline __main__."""

import pytest

from ccas.pipeline.__main__ import _parse_args
from ccas.pipeline.options import PipelineOptions


def test_parse_args_maps_flags_to_options() -> None:
    """各旗標（含 user-guide §7 的 --from / --to）對應到 PipelineOptions 欄位。"""
    cases: list[tuple[list[str], PipelineOptions]] = [
        ([], PipelineOptions()),
        (["--force"], PipelineOptions(force=True)),
        (["--bank", "CTBC"], PipelineOptions(bank_code="CTBC")),
        (["--year", "2026"], PipelineOptions(year=2026)),
        (["--month", "3"], PipelineOptions(month=3)),
        (
            ["--force", "--bank", "CTBC", "--year", "2026", "--month", "3"],
            PipelineOptions(force=True, bank_code="CTBC", year=2026, month=3),
        ),
        (["--from", "decrypt"], PipelineOptions(from_stage="decrypt")),
        (["--to", "parse"], PipelineOptions(to_stage="parse")),
        (
            ["--from", "decrypt", "--to", "classify"],
            PipelineOptions(from_stage="decrypt", to_stage="classify"),
        ),
        (
            ["--force", "--bank", "CTBC", "--from", "parse", "--to", "classify"],
            PipelineOptions(
                force=True, bank_code="CTBC", from_stage="parse", to_stage="classify"
            ),
        ),
        # 階段名稱不在 CLI 驗證，交由 orchestrator 處理
        (["--from", "nonexistent"], PipelineOptions(from_stage="nonexistent")),
    ]
    for argv, expected in cases:
        assert _parse_args(argv) == expected, argv


def test_parse_args_rejects_out_of_range_year_and_month() -> None:
    for argv in (["--month", "13"], ["--month", "0"]):
        with pytest.raises(SystemExit):
            _parse_args(argv)
    for argv in (["--year", "0"], ["--year", "2100"]):
        with pytest.raises((SystemExit, ValueError)):
            _parse_args(argv)
