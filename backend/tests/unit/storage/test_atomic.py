"""Atomic file write tests."""

import os
import stat
from pathlib import Path

import pytest

import ccas.storage.atomic as atomic


def test_conditional_atomic_write_preserves_concurrently_changed_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "statement.pdf"
    path.write_bytes(b"original")
    snapshot = path.stat()
    path.write_bytes(b"newer concurrent content")

    writer = getattr(atomic, "atomic_write_bytes_if_unchanged", None)
    assert callable(writer)
    replaced = writer(path, b"ciphertext", expected_stat=snapshot, mode=0o600)

    assert replaced is False
    assert path.read_bytes() == b"newer concurrent content"
    assert list(tmp_path.glob(".*.tmp")) == []


def test_atomic_replace_via_applies_mode_fsync_and_cleans_up_on_error(
    tmp_path: Path,
) -> None:
    target = tmp_path / "out.bin"
    target.write_bytes(b"old")

    def _write_new(p: Path) -> None:
        p.write_bytes(b"new-payload")

    atomic.atomic_replace_via(target, _write_new, mode=0o600)
    assert target.read_bytes() == b"new-payload"
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert list(tmp_path.glob(".*.tmp")) == []

    def _boom(p: Path) -> None:
        p.write_bytes(b"partial")
        raise RuntimeError("producer failed")

    with pytest.raises(RuntimeError, match="producer failed"):
        atomic.atomic_replace_via(target, _boom, mode=0o600)

    assert target.read_bytes() == b"new-payload"
    assert list(tmp_path.glob(".*.tmp")) == []
