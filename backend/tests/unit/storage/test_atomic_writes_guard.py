"""AST guard ensuring production file writes use ``ccas.storage.atomic``.

Past security and reliability fixes repeatedly replaced raw file writes:
- ``9e3e769``: OAuth token write-then-chmod race window
- ``b243f35``: decryptor in-place PDF overwrites leaving half-written files
- ``2428c00``: ingestor ``staged_path.write_bytes`` leaving partial PDFs

Direct ``Path.write_bytes()``, ``Path.write_text()``, write-mode ``open()``,
and write-mode ``os.fdopen()`` are forbidden across ``ccas/`` outside the
single atomic-write owner (``storage/atomic.py``) and one-time ``O_CREAT |
O_EXCL`` master-key creation (``storage/secrets.py``). Use
``ccas.storage.atomic.atomic_write_bytes``, ``atomic_replace_via``, or
``ccas.storage.statement_pdfs.write_statement_pdf`` instead.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[3] / "src" / "ccas"

# Intentional low-level write owners:
# - storage/atomic.py: owns temp-file -> fsync -> os.replace atomic writes.
# - storage/secrets.py: creates master.key exclusively via os.open(O_CREAT|O_EXCL).
_ALLOWED_FILES = frozenset(
    {
        Path("storage/atomic.py"),
        Path("storage/secrets.py"),
    }
)

_WRITE_MODE_CHARS = frozenset({"w", "a", "x", "+"})
_DIRECT_WRITE_METHODS = frozenset({"write_bytes", "write_text"})


def _mode_is_writable(node: ast.AST | None) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return any(ch in _WRITE_MODE_CHARS for ch in node.value)
    return False


def _extract_mode_arg(call: ast.Call, positional_index: int) -> ast.AST | None:
    if len(call.args) > positional_index:
        return call.args[positional_index]
    for kw in call.keywords:
        if kw.arg == "mode":
            return kw.value
    return None


def find_raw_file_writes(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, reason)`` for non-atomic file writes in *source*."""
    tree = ast.parse(source)
    offenders: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        # Path.write_bytes / Path.write_text (direct call or passed to to_thread)
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _DIRECT_WRITE_METHODS
            and isinstance(node.ctx, ast.Load)
        ):
            offenders.append((node.lineno, f".{node.attr}"))
            continue

        if not isinstance(node, ast.Call):
            continue

        # Path.open("w" / ...)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "open":
            if _mode_is_writable(_extract_mode_arg(node, 0)):
                offenders.append((node.lineno, ".open() in write mode"))
            continue

        # builtin open(path, "w" / ...)
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            if _mode_is_writable(_extract_mode_arg(node, 1)):
                offenders.append((node.lineno, "open() in write mode"))
            continue

        # os.fdopen(fd, "w" / ...)
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "os"
            and node.func.attr == "fdopen"
            and _mode_is_writable(_extract_mode_arg(node, 1))
        ):
            offenders.append((node.lineno, "os.fdopen() in write mode"))

    return sorted(set(offenders))


def test_production_file_writes_go_through_storage_atomic() -> None:
    """Every production file write outside storage/atomic.py must be atomic."""
    offenders: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT)
        if rel in _ALLOWED_FILES:
            continue
        for lineno, reason in find_raw_file_writes(path.read_text(encoding="utf-8")):
            offenders.append(f"{rel}:{lineno} ({reason})")

    assert offenders == [], (
        "Use ccas.storage.atomic.atomic_write_bytes / atomic_replace_via or "
        "ccas.storage.statement_pdfs.write_statement_pdf instead of raw file "
        "writes: " + ", ".join(offenders)
    )
