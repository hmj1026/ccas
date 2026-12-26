"""Package layering guards — prevent upward and cross-layer import cycles.

這組測試固化跨套件依賴方向不變量：

1. ``ccas.shared.*``（動態掃描全部檔案）不得向上依賴 ``pipeline``、``parser``、
   ``services``、``api``、``ingestor``、``decryptor``、``classifier``、``bot``、
   ``scheduler``、``mcp``（只可依賴標準函式庫／第三方與 ``storage`` / ``shared``）。
2. ``ccas.services.*``、``ccas.classifier.*``、``ccas.api.*``（動態掃描全部檔案）
   不得 import ``ccas.parser``；需要跨層共用的領域值／常數須放在 ``ccas.shared``。
3. 既有 ``ccas.pipeline.{options,progress,filters}`` 的公開符號必須與
   ``ccas.shared.*`` 指向同一物件（re-export，外部呼叫端零破壞）。
4. stage 模組（ingestor/parser/decryptor/classifier/bot）不得再 import
   已解耦的 ``ccas.pipeline.{options,progress,filters}``。

匯入偵測一律走 AST（``import`` / ``from ... import``），避免 docstring 內
提及模組名造成的字串誤判。
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[3] / "src" / "ccas"

_FORBIDDEN_FOR_SHARED_PREFIXES = (
    "ccas.pipeline",
    "ccas.parser",
    "ccas.services",
    "ccas.api",
    "ccas.ingestor",
    "ccas.decryptor",
    "ccas.classifier",
    "ccas.bot",
    "ccas.scheduler",
    "ccas.mcp",
)

_PACKAGES_FORBIDDEN_FROM_PARSER = (
    "services",
    "classifier",
    "api",
)

STAGE_MODULE_FILES = [
    "ingestor/job.py",
    "parser/job.py",
    "parser/staging.py",
    "decryptor/job.py",
    "decryptor/staging.py",
    "classifier/job.py",
    "bot/job.py",
]

# P3-1 解耦範疇：progress / options / filters 三模組。``pipeline.summary``
# 的 ``NotifySummary`` 為刻意置於 pipeline 層以打破 pipeline→bot 反向相依
# （見 pipeline/summary.py docstring），屬已定案設計，不在本次解耦範疇。
DECOUPLED_PIPELINE_MODULES = {
    "ccas.pipeline.options",
    "ccas.pipeline.progress",
    "ccas.pipeline.filters",
}


def _imported_modules_from_source(source: str) -> set[str]:
    """回傳原始碼中所有被 import 的完整模組名（含 ``from X import`` 的 X）。"""
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.add(node.module)
    return modules


def _imported_modules(source_path: Path) -> set[str]:
    return _imported_modules_from_source(source_path.read_text(encoding="utf-8"))


def _matches_prefix(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(f"{prefix}.")


def find_forbidden_parser_imports(source: str) -> list[str]:
    """Return any ``ccas.parser`` imports found in *source*."""
    return sorted(
        m
        for m in _imported_modules_from_source(source)
        if _matches_prefix(m, "ccas.parser")
    )


def test_shared_package_does_not_import_higher_layers() -> None:
    """Every module under ccas.shared must stay free of upward dependencies."""
    offenders: list[str] = []
    for path in sorted((SRC_ROOT / "shared").rglob("*.py")):
        rel = path.relative_to(SRC_ROOT)
        for module in sorted(_imported_modules(path)):
            if any(_matches_prefix(module, p) for p in _FORBIDDEN_FOR_SHARED_PREFIXES):
                offenders.append(f"{rel} -> {module}")
    assert not offenders, (
        "ccas.shared modules must not import higher layers: " + ", ".join(offenders)
    )


def test_services_classifier_and_api_do_not_import_parser() -> None:
    """services, classifier, and api must not import ccas.parser.

    Put cross-layer value types or constants in ``ccas.shared`` instead so
    parser internals cannot create package import cycles.
    """
    offenders: list[str] = []
    for pkg in _PACKAGES_FORBIDDEN_FROM_PARSER:
        for path in sorted((SRC_ROOT / pkg).rglob("*.py")):
            rel = path.relative_to(SRC_ROOT)
            for module in find_forbidden_parser_imports(
                path.read_text(encoding="utf-8")
            ):
                offenders.append(f"{rel} -> {module}")
    assert not offenders, (
        "Move shared domain types/constants to ccas.shared instead of importing "
        "ccas.parser from services/classifier/api: " + ", ".join(offenders)
    )


def test_shared_pipeline_types_exposes_pipeline_options() -> None:
    from ccas.shared.pipeline_types import PipelineOptions

    assert PipelineOptions().force is False


def test_pipeline_reexports_are_same_object() -> None:
    """pipeline 層公開符號須與 shared 指向同一物件（re-export 相容）。"""
    from ccas.pipeline import filters as pipeline_filters
    from ccas.pipeline import options as pipeline_options
    from ccas.pipeline import progress as pipeline_progress
    from ccas.shared import filters as shared_filters
    from ccas.shared import pipeline_types as shared_types
    from ccas.shared import progress as shared_progress

    assert pipeline_options.PipelineOptions is shared_types.PipelineOptions
    assert pipeline_progress.ProgressReporter is shared_progress.ProgressReporter
    assert (
        pipeline_progress.NoopProgressReporter is shared_progress.NoopProgressReporter
    )
    assert (
        pipeline_filters.apply_pipeline_filters is shared_filters.apply_pipeline_filters
    )


def test_stage_modules_do_not_import_decoupled_pipeline_modules() -> None:
    """stage 模組不得再向上 import 已解耦的 pipeline 模組。"""
    offenders: list[str] = []
    for rel in STAGE_MODULE_FILES:
        imported = _imported_modules(SRC_ROOT / rel)
        for module in imported & DECOUPLED_PIPELINE_MODULES:
            offenders.append(f"{rel} → {module}")
    assert not offenders, f"stage 模組仍向上依賴已解耦的 pipeline 模組: {offenders}"
