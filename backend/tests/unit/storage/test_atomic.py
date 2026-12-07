"""Conditional atomic write tests."""

from pathlib import Path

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
