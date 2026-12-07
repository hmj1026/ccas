"""批次解密 job 的整合測試：多附件混合情境與 batch summary。"""

import os
from datetime import datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pikepdf
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ccas.decryptor.decrypt import DecryptionError, DecryptResult
from ccas.decryptor.job import run_decryption_job
from ccas.ingestor.staging import resolve_staged_path
from ccas.pipeline.options import PipelineOptions
from ccas.storage.models import Base, StagedAttachment
from ccas.storage.secrets import MasterKeyManager
from tests.integration.conftest import fail_first_commit

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("TELEGRAM_CHAT_ID", "12345")
os.environ.setdefault("API_TOKEN", "test")

TEST_STAGING_DIR = "/tmp/test-staging"


async def _create_test_session():
    """建立 in-memory DB + session。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    return engine, session_factory


def _resolved_test_path(raw_path: str, staging_dir: str = TEST_STAGING_DIR) -> str:
    return str(resolve_staged_path(staging_dir, raw_path))


def _make_attachment(
    bank_code: str,
    message_id: str,
    attachment_id: str,
    status: str = "staged",
    staged_path: str = "/data/staging/test/bill.pdf",
) -> StagedAttachment:
    return StagedAttachment(
        bank_code=bank_code,
        gmail_message_id=message_id,
        gmail_attachment_id=attachment_id,
        message_date=datetime(2026, 3, 10),
        original_filename=f"{attachment_id}.pdf",
        staged_path=staged_path,
        status=status,
    )


class TestMixedBatchScenario:
    """多附件混合情境（成功解密、透通、失敗）的測試案例。"""

    @patch("ccas.decryptor.job.get_settings")
    async def test_decrypt_stage_encrypts_passworded_and_unprotected_pdfs(
        self, mock_get_settings, tmp_path: Path
    ) -> None:
        engine, session_factory = await _create_test_session()
        staging_root = tmp_path / "staging"
        (staging_root / "CTBC").mkdir(parents=True)
        (staging_root / "CATHAY").mkdir(parents=True)
        passworded_path = staging_root / "CTBC" / "passworded.pdf"
        unprotected_path = staging_root / "CATHAY" / "unprotected.pdf"

        with pikepdf.new() as pdf:
            pdf.add_blank_page()
            pdf.save(
                passworded_path,
                encryption=pikepdf.Encryption(owner="owner", user="bank-password"),
            )
        with pikepdf.new() as pdf:
            pdf.add_blank_page()
            pdf.save(unprotected_path)

        manager = MasterKeyManager(tmp_path / "secrets" / "master.key")
        settings = MagicMock()
        settings.staging_dir = str(staging_root)
        settings.master_key_manager = manager
        settings.get_pdf_password.side_effect = lambda code: (
            "bank-password" if code == "CTBC" else None
        )
        settings.get_pdf_passwords.return_value = []
        mock_get_settings.return_value = settings

        async with session_factory() as session:
            session.add(
                _make_attachment(
                    "CTBC",
                    "msg-passworded",
                    "att-passworded",
                    staged_path="CTBC/passworded.pdf",
                )
            )
            session.add(
                _make_attachment(
                    "CATHAY",
                    "msg-unprotected",
                    "att-unprotected",
                    staged_path="CATHAY/unprotected.pdf",
                )
            )
            await session.commit()

            summary = await run_decryption_job(session)

            assert summary.decrypted_count == 1
            assert summary.passthrough_count == 1
            assert summary.failed_count == 0
            for path in (passworded_path, unprotected_path):
                ciphertext = path.read_bytes()
                assert not ciphertext.startswith(b"%PDF-")
                plaintext = manager.decrypt_bytes(ciphertext)
                with pikepdf.open(BytesIO(plaintext)) as pdf:
                    assert len(pdf.pages) == 1
            assert not list(staging_root.rglob(".*.tmp"))

        await engine.dispose()

    @patch("ccas.decryptor.job.asyncio.to_thread")
    @patch("ccas.decryptor.job.get_settings")
    async def test_mixed_batch_summary(self, mock_get_settings, mock_to_thread):
        """驗證 batch summary 正確統計成功、透通與失敗。"""
        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            # Attachment 1: encrypted, will succeed
            session.add(
                _make_attachment("CTBC", "msg-1", "att-1", staged_path="/tmp/1.pdf")
            )
            # Attachment 2: unencrypted, will passthrough
            session.add(
                _make_attachment("CATHAY", "msg-2", "att-2", staged_path="/tmp/2.pdf")
            )
            # Attachment 3: encrypted, wrong password, will fail
            session.add(
                _make_attachment("ESUN", "msg-3", "att-3", staged_path="/tmp/3.pdf")
            )
            # Attachment 4: already decrypted, should be skipped (not fetched)
            session.add(
                _make_attachment(
                    "CTBC",
                    "msg-4",
                    "att-4",
                    status="decrypted",
                    staged_path="/tmp/4.pdf",
                )
            )
            await session.commit()

            mock_settings = MagicMock()
            mock_settings.get_pdf_password.side_effect = lambda code: {
                "CTBC": "correct_pw",
                "CATHAY": None,
                "ESUN": "wrong_pw",
            }.get(code.upper())
            mock_settings.staging_dir = TEST_STAGING_DIR
            mock_get_settings.return_value = mock_settings

            async def fake_to_thread(fn, *args):
                pdf_path = args[0]
                if str(pdf_path) == _resolved_test_path("/tmp/1.pdf"):
                    return DecryptResult(needed_decryption=True)
                if str(pdf_path) == _resolved_test_path("/tmp/2.pdf"):
                    return DecryptResult(needed_decryption=False)
                if str(pdf_path) == _resolved_test_path("/tmp/3.pdf"):
                    raise DecryptionError("Invalid password")
                raise AssertionError(f"Unexpected call: {pdf_path}")

            mock_to_thread.side_effect = fake_to_thread

            summary = await run_decryption_job(session)

            assert summary.decrypted_count == 1
            assert summary.passthrough_count == 1
            assert summary.failed_count == 1
            assert summary.skipped_count == 0
            assert len(summary.errors) == 1
            assert "Invalid password" in summary.errors[0]

        await engine.dispose()

    @patch("ccas.decryptor.job.asyncio.to_thread")
    @patch("ccas.decryptor.job.get_settings")
    async def test_failed_attachment_status_persisted(
        self, mock_get_settings, mock_to_thread
    ):
        """解密失敗的附件狀態與 error_reason 被正確持久化。"""
        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                _make_attachment(
                    "ESUN",
                    "msg-fail",
                    "att-fail",
                    staged_path="/tmp/f.pdf",
                )
            )
            await session.commit()

            mock_settings = MagicMock()
            mock_settings.get_pdf_password.return_value = "bad_pw"
            mock_settings.staging_dir = TEST_STAGING_DIR
            mock_get_settings.return_value = mock_settings

            async def fake_to_thread(fn, *args):
                raise DecryptionError("Invalid password")

            mock_to_thread.side_effect = fake_to_thread

            await run_decryption_job(session)

            stmt = select(StagedAttachment).where(
                StagedAttachment.gmail_attachment_id == "att-fail"
            )
            result = await session.execute(stmt)
            record = result.scalar_one()
            assert record.status == "decrypt_failed"
            assert record.error_reason is not None
            assert "Invalid password" in record.error_reason

        await engine.dispose()

    @patch("ccas.decryptor.job.asyncio.to_thread")
    @patch("ccas.decryptor.job.get_settings")
    async def test_decrypt_oserror_marks_attachment_failed(
        self, mock_get_settings, mock_to_thread
    ):
        """解密期間的 OSError（例如 atomic save/replace 失敗）→ decrypt_failed。

        驗證底層 I/O 例外不被吞掉：附件狀態落到 decrypt_failed，且 error_reason
        非 None 並帶有原始錯誤訊息。
        """
        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                _make_attachment(
                    "CTBC",
                    "msg-io",
                    "att-io",
                    staged_path="/tmp/io.pdf",
                )
            )
            await session.commit()

            mock_settings = MagicMock()
            mock_settings.get_pdf_password.return_value = "correct_pw"
            mock_settings.staging_dir = TEST_STAGING_DIR
            mock_get_settings.return_value = mock_settings

            async def fake_to_thread(fn, *args):
                raise OSError("disk full during atomic save")

            mock_to_thread.side_effect = fake_to_thread

            summary = await run_decryption_job(session)

            assert summary.failed_count == 1
            assert summary.decrypted_count == 0

            stmt = select(StagedAttachment).where(
                StagedAttachment.gmail_attachment_id == "att-io"
            )
            result = await session.execute(stmt)
            record = result.scalar_one()
            assert record.status == "decrypt_failed"
            assert record.error_reason is not None
            assert "disk full during atomic save" in record.error_reason

        await engine.dispose()

    @patch("ccas.decryptor.job.asyncio.to_thread")
    @patch("ccas.decryptor.job.get_settings")
    async def test_single_failure_does_not_abort_batch(
        self, mock_get_settings, mock_to_thread
    ):
        """單筆失敗不中止整批，後續附件仍被處理。"""
        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                _make_attachment("FAIL", "msg-1", "att-1", staged_path="/tmp/a.pdf")
            )
            session.add(
                _make_attachment("OK", "msg-2", "att-2", staged_path="/tmp/b.pdf")
            )
            await session.commit()

            mock_settings = MagicMock()
            mock_settings.get_pdf_password.return_value = None
            mock_settings.staging_dir = TEST_STAGING_DIR
            mock_get_settings.return_value = mock_settings

            call_paths = []

            async def fake_to_thread(fn, *args):
                pdf_path = args[0]
                call_paths.append(str(pdf_path))
                if str(pdf_path) == _resolved_test_path("/tmp/a.pdf"):
                    raise DecryptionError("Password not found in settings")
                return DecryptResult(needed_decryption=False)

            mock_to_thread.side_effect = fake_to_thread

            summary = await run_decryption_job(session)

            assert call_paths == [
                _resolved_test_path("/tmp/a.pdf"),
                _resolved_test_path("/tmp/b.pdf"),
            ]
            assert summary.failed_count == 1
            assert summary.passthrough_count == 1

        await engine.dispose()

    @patch("ccas.decryptor.job.asyncio.to_thread")
    @patch("ccas.decryptor.job.get_settings")
    async def test_empty_batch_returns_zero_summary(
        self, mock_get_settings, mock_to_thread
    ):
        """沒有待解密附件時回傳全零 summary。"""
        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            summary = await run_decryption_job(session)

            assert summary.decrypted_count == 0
            assert summary.passthrough_count == 0
            assert summary.failed_count == 0
            assert summary.skipped_count == 0
            mock_to_thread.assert_not_called()

        await engine.dispose()


class TestCommitFailure:
    """Per-item commit 失敗：計入失敗並寫入 decrypt_failed，不得默默停在 staged。"""

    @patch("ccas.decryptor.job.asyncio.to_thread")
    @patch("ccas.decryptor.job.get_settings")
    async def test_commit_failure_is_counted_and_persisted_as_decrypt_failed(
        self, mock_get_settings, mock_to_thread, monkeypatch
    ):
        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                _make_attachment("CTBC", "msg-c", "att-c", staged_path="/tmp/c.pdf")
            )
            await session.commit()

            mock_settings = MagicMock()
            mock_settings.get_pdf_password.return_value = "pw"
            mock_settings.staging_dir = TEST_STAGING_DIR
            mock_get_settings.return_value = mock_settings

            async def fake_to_thread(fn, *args):
                return DecryptResult(needed_decryption=True)

            mock_to_thread.side_effect = fake_to_thread

            fail_first_commit(monkeypatch, session)
            summary = await run_decryption_job(session)

            assert summary.decrypted_count == 0
            assert summary.failed_count == 1
            assert len(summary.errors) == 1
            assert "database is locked" in summary.errors[0]

            record = (
                await session.execute(
                    select(StagedAttachment).where(
                        StagedAttachment.gmail_attachment_id == "att-c"
                    )
                )
            ).scalar_one()
            assert record.status == "decrypt_failed"
            assert record.error_reason is not None

        await engine.dispose()

    @patch("ccas.decryptor.job.asyncio.to_thread")
    @patch("ccas.decryptor.job.get_settings")
    async def test_commit_failure_does_not_break_following_attachments(
        self, mock_get_settings, mock_to_thread, monkeypatch
    ):
        """rollback expires every ORM object; the next attachment must still run."""
        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                _make_attachment("CTBC", "msg-1", "att-1", staged_path="/tmp/1.pdf")
            )
            session.add(
                _make_attachment("CTBC", "msg-2", "att-2", staged_path="/tmp/2.pdf")
            )
            await session.commit()

            mock_settings = MagicMock()
            mock_settings.get_pdf_password.return_value = "pw"
            mock_settings.staging_dir = TEST_STAGING_DIR
            mock_get_settings.return_value = mock_settings

            async def fake_to_thread(fn, *args):
                return DecryptResult(needed_decryption=True)

            mock_to_thread.side_effect = fake_to_thread

            fail_first_commit(monkeypatch, session)
            summary = await run_decryption_job(session)

            assert summary.failed_count == 1
            assert summary.decrypted_count == 1
            rows = await session.execute(
                select(StagedAttachment.gmail_attachment_id, StagedAttachment.status)
            )
            statuses = {att_id: status for att_id, status in rows.all()}
            assert statuses == {"att-1": "decrypt_failed", "att-2": "decrypted"}

        await engine.dispose()

    @patch("ccas.decryptor.job.asyncio.to_thread")
    @patch("ccas.decryptor.job.get_settings")
    async def test_refresh_failure_does_not_break_following_attachments(
        self, mock_get_settings, mock_to_thread, monkeypatch
    ):
        """rollback expires every ORM object; the next attachment must still run."""
        engine, session_factory = await _create_test_session()
        async with session_factory() as session:
            session.add(
                _make_attachment("CTBC", "msg-1", "att-1", staged_path="/tmp/1.pdf")
            )
            session.add(
                _make_attachment("CTBC", "msg-2", "att-2", staged_path="/tmp/2.pdf")
            )
            session.add(
                _make_attachment("CTBC", "msg-3", "att-3", staged_path="/tmp/3.pdf")
            )
            await session.commit()

            mock_settings = MagicMock()
            mock_settings.get_pdf_password.return_value = "pw"
            mock_settings.staging_dir = TEST_STAGING_DIR
            mock_get_settings.return_value = mock_settings

            async def fake_to_thread(fn, *args):
                return DecryptResult(needed_decryption=True)

            mock_to_thread.side_effect = fake_to_thread

            fail_first_commit(monkeypatch, session)
            refresh = session.refresh

            async def fail_second_attachment(instance, *args, **kwargs):
                if inspect(instance).identity == (2,):
                    raise RuntimeError("injected refresh failure")
                await refresh(instance, *args, **kwargs)

            monkeypatch.setattr(session, "refresh", fail_second_attachment)
            summary = await run_decryption_job(session)

            assert summary.failed_count == 2
            assert summary.decrypted_count == 1
            rows = await session.execute(
                select(StagedAttachment.gmail_attachment_id, StagedAttachment.status)
            )
            statuses = {att_id: status for att_id, status in rows.all()}
            assert statuses == {
                "att-1": "decrypt_failed",
                "att-2": "staged",
                "att-3": "decrypted",
            }

        await engine.dispose()

    @patch("ccas.decryptor.job.get_settings")
    async def test_force_retry_passes_through_pdf_after_commit_failure(
        self, mock_get_settings, tmp_path, monkeypatch
    ):
        path = tmp_path / "statement.pdf"
        with pikepdf.Pdf.new() as pdf:
            pdf.add_blank_page()
            pdf.save(path, encryption=pikepdf.Encryption(owner="owner", user="pw"))
        manager = MasterKeyManager(tmp_path / "master.key")
        mock_get_settings.return_value.staging_dir = tmp_path
        mock_get_settings.return_value.get_pdf_password.return_value = "pw"
        mock_get_settings.return_value.get_pdf_passwords.return_value = []
        mock_get_settings.return_value.master_key_manager = manager
        engine, session_factory = await _create_test_session()
        try:
            async with session_factory() as session:
                session.add(
                    _make_attachment("CTBC", "msg", "att", staged_path=path.name)
                )
                await session.commit()
                fail_first_commit(monkeypatch, session)
                first = await run_decryption_job(session)
                assert (first.decrypted_count, first.failed_count) == (0, 1)
                ciphertext = path.read_bytes()
                assert not ciphertext.startswith(b"%PDF-")
                decrypted = manager.decrypt_bytes(ciphertext)
                with pikepdf.Pdf.open(BytesIO(decrypted)) as pdf:
                    assert len(pdf.pages) == 1
                second = await run_decryption_job(session, PipelineOptions(force=True))
                assert (second.passthrough_count, second.failed_count) == (1, 0)
                assert path.read_bytes() == ciphertext
                assert (
                    await session.scalar(select(StagedAttachment.status)) == "decrypted"
                )
        finally:
            await engine.dispose()
