"""Contract guards for bank_code normalization and whitelist enforcement.

``bank_code`` enters through API request bodies, path parameters, MCP tool
inputs, and CLI arguments. Past fixes (#03c4883, #4fb34cd, #25a61c9) repeatedly
patched missing ``A-Z0-9_-`` whitelists, missing 32-char column bounds, or
hand-rolled ``code.strip().upper()`` / duplicate ``_BANK_CODE_RE`` copies.

Use ``ccas.shared.validation.NormalizedBankCode`` on Pydantic request/input
models and ``ccas.storage.paths.normalize_bank_code`` on path/service inputs.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from ccas.api import schemas as api_schemas
from ccas.services import schemas as service_schemas
from ccas.storage.paths import BANK_CODE_MAX_LENGTH

SRC_ROOT = Path(__file__).resolve().parents[3] / "src" / "ccas"

_SCANNED_PACKAGES = (
    SRC_ROOT / "api" / "routers",
    SRC_ROOT / "services",
    SRC_ROOT / "decryptor",
    SRC_ROOT / "investments",
)

_BANK_CODE_VAR_NAMES = frozenset({"bank_code", "code"})
_DUPLICATE_CONST_NAMES = frozenset({"_BANK_CODE_RE", "_BANK_CODE_MAX_LENGTH"})


def _is_bank_code_var(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id in _BANK_CODE_VAR_NAMES


def find_hand_rolled_bank_code_validation(source: str) -> list[tuple[int, str]]:
    """Detect ad-hoc bank_code normalization or duplicated regex/length constants."""
    tree = ast.parse(source)
    offenders: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in _DUPLICATE_CONST_NAMES:
                    offenders.append(
                        (
                            node.lineno,
                            f"duplicate constant {target.id}; import "
                            "normalize_bank_code / BANK_CODE_MAX_LENGTH from "
                            "ccas.storage.paths",
                        )
                    )
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in _DUPLICATE_CONST_NAMES
        ):
            offenders.append(
                (
                    node.lineno,
                    f"duplicate constant {node.target.id}; import "
                    "normalize_bank_code / BANK_CODE_MAX_LENGTH from "
                    "ccas.storage.paths",
                )
            )
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "upper"
            and not node.args
            and isinstance(node.func.value, ast.Call)
            and isinstance(node.func.value.func, ast.Attribute)
            and node.func.value.func.attr == "strip"
            and not node.func.value.args
            and _is_bank_code_var(node.func.value.func.value)
        ):
            offenders.append(
                (
                    node.lineno,
                    "ad-hoc .strip().upper() on bank code; use "
                    "ccas.storage.paths.normalize_bank_code()",
                )
            )

    return sorted(set(offenders))


def _iter_write_bank_code_models() -> list[tuple[str, type[BaseModel]]]:
    models: list[tuple[str, type[BaseModel]]] = []
    for mod in (api_schemas, service_schemas):
        for name, obj in inspect.getmembers(mod, inspect.isclass):
            if not issubclass(obj, BaseModel) or obj is BaseModel:
                continue
            if obj.__module__ != mod.__name__:
                continue
            if not name.endswith(("Request", "Input")):
                continue
            if "bank_code" in obj.model_fields:
                models.append((f"{mod.__name__}.{name}", obj))
    return sorted(models)


@pytest.mark.parametrize(
    ("model_label", "model_cls"),
    _iter_write_bank_code_models(),
    ids=[label for label, _ in _iter_write_bank_code_models()],
)
def test_write_request_and_input_models_enforce_normalized_bank_code(
    model_label: str, model_cls: type[BaseModel]
) -> None:
    """Every Request/Input model with a bank_code field must use NormalizedBankCode."""
    field = model_cls.model_fields["bank_code"]
    assert field.annotation is not None
    field_type: Any = (
        Annotated[(field.annotation, *field.metadata)]
        if field.metadata
        else field.annotation
    )
    adapter = TypeAdapter(field_type)

    assert adapter.validate_python(" ctbc_1-x ") == "CTBC_1-X", (
        f"{model_label}.bank_code did not normalize via "
        "ccas.shared.validation.NormalizedBankCode"
    )

    bad_values = [
        "",
        "   ",
        "bad!code",
        "../etc",
        "中信",
        "A" * (BANK_CODE_MAX_LENGTH + 1),
    ]
    for bad in bad_values:
        with pytest.raises(ValidationError):
            adapter.validate_python(bad)


def test_routers_services_and_decryptor_do_not_hand_roll_bank_code() -> None:
    """Forbid duplicated bank_code regex/limits or .strip().upper() across layers."""
    offenders: list[str] = []
    for root in _SCANNED_PACKAGES:
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(SRC_ROOT)
            for lineno, reason in find_hand_rolled_bank_code_validation(
                path.read_text(encoding="utf-8")
            ):
                offenders.append(f"{rel}:{lineno} ({reason})")

    assert offenders == [], (
        "Use ccas.storage.paths.normalize_bank_code / BANK_CODE_MAX_LENGTH or "
        "ccas.shared.validation.NormalizedBankCode instead of hand-rolled "
        "bank_code checks: " + "; ".join(offenders)
    )
