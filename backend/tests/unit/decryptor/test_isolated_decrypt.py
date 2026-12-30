"""A PDF that hangs decryption must be stopped, and must not block the batch (#335).

These tests run the real child process. pikepdf hangs only when a wrapper
replaces ``pikepdf.open``; the child installs it through ``sitecustomize``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import pikepdf
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.decryptor.job import run_decryption_job
from ccas.shared.isolated import run_isolated
from ccas.storage.models import StagedAttachment, StagedAttachmentStatus
from ccas.storage.secrets import MasterKeyManager
from tests.conftest import build_test_settings
from tests.hang_guard import HANG_GUARD_SECONDS, time_out_once_started

pytestmark = pytest.mark.real_isolation

_HANG_ON_POISON = """
import time
from pathlib import Path

import pikepdf

real_open = pikepdf.open


def open_or_hang(source, *args, **kwargs):
    if "poison" in str(source):
        for _ in range(200):
            with Path({heartbeat!r}).open("a") as beat:
                beat.write(".")
            time.sleep(0.05)
    return real_open(source, *args, **kwargs)


pikepdf.open = open_or_hang
"""


def _pdf(*, password: str | None = None) -> bytes:
    output = BytesIO()
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        if password is None:
            pdf.save(output)
        else:
            pdf.save(
                output, encryption=pikepdf.Encryption(owner="owner", user=password)
            )
    return output.getvalue()


async def _attachment(session: AsyncSession, name: str) -> StagedAttachment:
    row = StagedAttachment(
        bank_code="CTBC",
        staged_path=f"CTBC/{name}.pdf",
        original_filename=f"{name}.pdf",
        gmail_message_id=name,
        gmail_attachment_id=name,
        message_date=datetime(2026, 3, 10),
        status=StagedAttachmentStatus.STAGED,
    )
    session.add(row)
    await session.commit()
    return row


@pytest.fixture
def staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "staging"
    (root / "CTBC").mkdir(parents=True)
    settings = build_test_settings(
        staging_dir=str(root),
        master_key_path=tmp_path / "master.key",
        pdf_parse_timeout_seconds=HANG_GUARD_SECONDS,
        pdf_password_overrides={"CTBC": "bank-password"},
    )
    monkeypatch.setattr("ccas.decryptor.job.get_settings", lambda: settings)
    return root


async def test_hung_decrypt_stops_and_the_batch_continues(
    db_session: AsyncSession,
    staging: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heartbeat = tmp_path / "heartbeat"
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        _HANG_ON_POISON.format(heartbeat=str(heartbeat))
    )
    monkeypatch.setenv("PYTHONPATH", str(hook))

    async def run_until_poison_hangs(
        fn: Any, source: Any, *args: Any, **kw: Any
    ) -> Any:
        call = run_isolated(fn, source, *args, **kw)
        if "poison" in str(source):
            return await time_out_once_started(call, heartbeat)
        return await call

    monkeypatch.setattr("ccas.decryptor.decrypt.run_isolated", run_until_poison_hangs)
    source = _pdf(password="bank-password")
    (staging / "CTBC" / "poison.pdf").write_bytes(source)
    (staging / "CTBC" / "good.pdf").write_bytes(source)
    poison = await _attachment(db_session, "poison")
    good = await _attachment(db_session, "good")

    summary = await run_decryption_job(db_session)

    beats = heartbeat.stat().st_size
    assert beats > 0
    await asyncio.sleep(0.5)
    assert heartbeat.stat().st_size == beats, "decryption is still running"
    assert (summary.failed_count, summary.decrypted_count) == (1, 1)
    # The stage wrote under a write lock: reload what it stored.
    await db_session.refresh(poison)
    await db_session.refresh(good)
    assert poison.status == StagedAttachmentStatus.DECRYPT_FAILED
    assert "逾時" in (poison.error_reason or "")
    assert good.status == StagedAttachmentStatus.DECRYPTED
    # The untouched original can be retried; nothing else was left behind.
    assert (staging / "CTBC" / "poison.pdf").read_bytes() == source
    assert sorted(path.name for path in (staging / "CTBC").iterdir()) == [
        "good.pdf",
        "poison.pdf",
    ]


async def test_child_outcomes_match_the_documented_error_reasons(
    db_session: AsyncSession, staging: Path, tmp_path: Path
) -> None:
    """Results and errors keep their meaning across the process boundary."""
    manager = MasterKeyManager(tmp_path / "master.key")
    stored = manager.encrypt_bytes(_pdf())
    sources = {
        "right": _pdf(password="bank-password"),
        "open": _pdf(),
        "stored": stored,
        "wrong": _pdf(password="another-password"),
        "broken": b"%PDF-1.7 not really a PDF",
    }
    rows = {}
    for name, content in sources.items():
        (staging / "CTBC" / f"{name}.pdf").write_bytes(content)
        rows[name] = await _attachment(db_session, name)

    summary = await run_decryption_job(db_session)

    assert (summary.decrypted_count, summary.passthrough_count) == (1, 2)
    assert summary.failed_count == 2
    for name in ("right", "open"):
        content = manager.decrypt_bytes((staging / "CTBC" / f"{name}.pdf").read_bytes())
        with pikepdf.open(BytesIO(content)) as pdf:
            assert len(pdf.pages) == 1
            assert not pdf.is_encrypted
    for row in rows.values():
        await db_session.refresh(row)
    assert "Invalid password (tried 1 candidates)" in (rows["wrong"].error_reason or "")
    assert rows["broken"].status == StagedAttachmentStatus.DECRYPT_FAILED
    assert rows["broken"].error_reason
    for name in ("stored", "wrong", "broken"):
        assert (staging / "CTBC" / f"{name}.pdf").read_bytes() == sources[name]
