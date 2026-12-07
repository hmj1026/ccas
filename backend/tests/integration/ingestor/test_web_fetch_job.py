"""Web-fetch integration tests: _process_web_fetch with mock fetcher."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.ingestor.fetcher.banks.fubon import FubonFetcher
from ccas.ingestor.fetcher.base import (
    BankFetcher,
    CredentialsNotConfiguredError,
    FetchError,
)
from ccas.ingestor.fetcher.registry import _FetcherRegistry
from ccas.ingestor.gmail_client import GmailMessage
from ccas.ingestor.job import _process_web_fetch, run_ingestion_job
from ccas.ingestor.lifecycle import StagingDisposition
from ccas.pipeline.lifecycle import RunLifecycle
from ccas.pipeline.orchestrator import _ingest_stage_summary
from ccas.pipeline.summary import PipelineSummary
from ccas.storage.models import Base, PipelineRunStatus, StagedAttachment

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("TELEGRAM_CHAT_ID", "12345")
os.environ.setdefault("API_TOKEN", "test")

_FAKE_PDF = b"%PDF-1.4 fake content"
_HTML_BODY = "<html><body><a>Download Bill</a></body></html>"
_TEST_BANK_CREDENTIALS = {
    (bank_code, key): "test-value"
    for bank_code in ("FUBON", "MOCKBANK")
    for key in ("NATIONAL_ID", "ROC_BIRTHDAY")
}


class _MockFetcher(BankFetcher):
    """Mock BankFetcher that always returns fixed PDF bytes."""

    @property
    def bank_code(self) -> str:
        return "MOCKBANK"

    def can_fetch(self, html_body: str) -> bool:
        return bool(html_body)

    def fetch_pdf(self, html_body: str, credentials: dict[str, str]) -> bytes:
        return _FAKE_PDF


class _ScenarioFubonFetcher(BankFetcher):
    """Scenario-controlled fetcher for run-level ingestion lifecycle tests."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []
        self.outcome = "credentials_missing"

    @property
    def bank_code(self) -> str:
        return "FUBON"

    def can_fetch(self, html_body: str) -> bool:
        return bool(html_body)

    def fetch_pdf(self, html_body: str, credentials: dict[str, str]) -> bytes:
        self.calls.append(dict(credentials))
        if self.outcome == "credentials_missing":
            raise CredentialsNotConfiguredError(
                "FUBON",
                "credentials_missing: Set both FUBON_NATIONAL_ID and "
                "FUBON_ROC_BIRTHDAY to fetch web statements.",
            )
        if self.outcome == "credentials_wrong":
            raise FetchError("FUBON", "credentials_wrong: Both values are required.")
        return _FAKE_PDF


async def _create_test_session():
    """Create in-memory DB + session."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    return engine, session_factory


def _web_fetch_message(
    message_id: str = "msg-web-001",
) -> GmailMessage:
    """Create a GmailMessage with html_body (no PDF attachments)."""
    return GmailMessage(
        message_id=message_id,
        message_date=datetime(2026, 4, 1),
        pdf_attachments=(),
        html_body=_HTML_BODY,
    )


def _fubon_web_fetch_message(message_id: str) -> GmailMessage:
    return GmailMessage(
        message_id=message_id,
        message_date=datetime(2026, 4, 1),
        pdf_attachments=(),
        html_body=(
            '<html><a href="https://fbmbill.taipeifubon.com.tw/statement">'
            "Download Bill</a></html>"
        ),
    )


class TestProcessWebFetch:
    """_process_web_fetch() integration tests."""

    async def test_creates_staged_record_with_web_fetch_source(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        """Successful web-fetch creates StagedAttachment with web_fetch source."""
        engine, session_factory = await _create_test_session()
        mock_registry = _FetcherRegistry()
        mock_registry.register(_MockFetcher())

        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            message = _web_fetch_message()

            with patch("ccas.ingestor.fetcher.fetcher_registry", mock_registry):
                outcome = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

            stmt = select(StagedAttachment).where(
                StagedAttachment.bank_code == "MOCKBANK"
            )
            result = await session.execute(stmt)
            records = list(result.scalars().all())

            assert len(records) == 1
            record = records[0]
            assert record.source_type == "web_fetch"
            assert record.status == "staged"
            assert record.gmail_attachment_id == "web_fetch_msg-web-001"
            assert outcome is not None
            assert outcome.disposition == StagingDisposition.STAGED

        await engine.dispose()


class TestMissingFubonCredentials:
    @pytest.mark.parametrize(
        ("national_id", "birthday"),
        [("", ""), ("  ", "  "), ("", "  "), ("  ", "")],
    )
    async def test_real_fubon_fetcher_handles_missing_and_blank_credentials(
        self,
        national_id: str,
        birthday: str,
        tmp_path: Path,
        ingestion_settings_factory,
    ):
        engine, session_factory = await _create_test_session()
        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )
        registry = _FetcherRegistry()
        registry.register(FubonFetcher())
        credentials = {
            "NATIONAL_ID": national_id,
            "ROC_BIRTHDAY": birthday,
        }

        async def resolve_credential(session, current_settings, bank_code, key):
            return credentials[key]

        with (
            patch("ccas.ingestor.fetcher.fetcher_registry", registry),
            patch(
                "ccas.ingestor.job.resolve_bank_credential",
                new=AsyncMock(side_effect=resolve_credential),
            ),
            patch(
                "ccas.ingestor.fetcher.banks.fubon.flow.download",
                new_callable=AsyncMock,
            ) as download,
        ):
            async with session_factory() as session:
                message = _fubon_web_fetch_message(
                    f"msg-fubon-credential-{len(national_id)}-{len(birthday)}"
                )
                outcome = await _process_web_fetch(
                    session,
                    "FUBON",
                    message,
                    str(tmp_path),
                    settings,
                )
                record = await session.scalar(select(StagedAttachment))

                assert outcome is not None
                assert record is not None
                download.assert_not_awaited()
                if not national_id and not birthday:
                    assert outcome.disposition == StagingDisposition.SKIPPED
                    assert record.status == "fetch_credentials_missing"
                    assert record.error_reason is not None
                    assert "/setup/login-credentials" in record.error_reason
                    assert "下一次 Ingestion 會自動重試" in record.error_reason
                    assert outcome.warning_message is not None
                    assert "下一次 Ingestion 會自動重試" in outcome.warning_message
                else:
                    assert outcome.disposition == StagingDisposition.FAILED
                    assert record.status == "failed"
                    assert "credentials_wrong:" in (record.error_reason or "")

        await engine.dispose()

    async def test_missing_credentials_skip_once_per_run_and_retry_when_set(
        self, tmp_path: Path, caplog, ingestion_settings_factory
    ):
        engine, session_factory = await _create_test_session()
        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            gmail_credentials_path="fake-credentials.json",
            gmail_token_path="fake-token.json",
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )
        messages = [
            _fubon_web_fetch_message("msg-fubon-missing-1"),
            _fubon_web_fetch_message("msg-fubon-missing-2"),
        ]
        bank = SimpleNamespace(bank_code="FUBON", gmail_filter="from:fubon")
        credentials = {"NATIONAL_ID": "", "ROC_BIRTHDAY": ""}

        async def resolve_credential(session, current_settings, bank_code, key):
            return credentials[key]

        registry = _FetcherRegistry()
        fetcher = _ScenarioFubonFetcher()
        registry.register(fetcher)

        with (
            patch("ccas.ingestor.job.get_settings", return_value=settings),
            patch("ccas.ingestor.job.load_credentials", return_value=object()),
            patch("ccas.ingestor.job.build_gmail_service", return_value=object()),
            patch(
                "ccas.ingestor.job._fetch_active_banks",
                new=AsyncMock(return_value=[bank]),
            ),
            patch(
                "ccas.ingestor.job.search_messages",
                return_value=messages,
            ),
            patch(
                "ccas.ingestor.job.resolve_bank_credential",
                new=AsyncMock(side_effect=resolve_credential),
            ),
            patch("ccas.ingestor.fetcher.fetcher_registry", registry),
        ):
            async with session_factory() as session:
                with caplog.at_level(logging.INFO):
                    first = await run_ingestion_job(session)
                    first_warnings = [
                        record
                        for record in caplog.records
                        if record.levelno == logging.WARNING
                        and "FUBON" in record.getMessage()
                    ]
                    skipped_records = list(
                        (
                            await session.execute(
                                select(
                                    StagedAttachment.status,
                                    StagedAttachment.error_reason,
                                ).order_by(StagedAttachment.id)
                            )
                        ).all()
                    )

                    caplog.clear()
                    second = await run_ingestion_job(session)
                    second_warnings = [
                        record
                        for record in caplog.records
                        if record.levelno == logging.WARNING
                        and "FUBON" in record.getMessage()
                    ]
                    second_retry_logs = [
                        record
                        for record in caplog.records
                        if "自動重試附件" in record.getMessage()
                    ]

                    credentials.update(NATIONAL_ID="configured-id")
                    fetcher.outcome = "credentials_wrong"
                    caplog.clear()
                    partial = await run_ingestion_job(session)
                    partial_records = list(
                        (
                            await session.execute(
                                select(StagedAttachment.status).order_by(
                                    StagedAttachment.id
                                )
                            )
                        ).scalars()
                    )

                    credentials.update(ROC_BIRTHDAY="configured-birthday")
                    fetcher.outcome = "success"
                    caplog.clear()
                    third = await run_ingestion_job(session)

                assert first.failed_count == 0
                assert first.skipped_count == 2
                assert first.errors == []
                assert len(first_warnings) == 1
                assert "/setup/login-credentials" in first_warnings[0].getMessage()
                assert "下一次 Ingestion 會自動重試" in first_warnings[0].getMessage()
                run_result = RunLifecycle.classify(
                    PipelineSummary(
                        stages=(_ingest_stage_summary(first),), total_seconds=0
                    )
                )
                assert run_result.status == PipelineRunStatus.SUCCEEDED
                assert {status for status, _ in skipped_records} == {
                    "fetch_credentials_missing"
                }
                assert all(
                    "FUBON_NATIONAL_ID" in (error_reason or "")
                    and "FUBON_ROC_BIRTHDAY" in (error_reason or "")
                    and "/setup/login-credentials" in (error_reason or "")
                    for _, error_reason in skipped_records
                )
                assert second.failed_count == 0
                assert second.skipped_count == 2
                assert second.errors == []
                assert len(second_warnings) == 1
                assert len(second_retry_logs) == 2
                assert all(
                    "status=fetch_credentials_missing" in record.getMessage()
                    for record in second_retry_logs
                )
                assert partial.failed_count == 2
                assert partial.skipped_count == 0
                assert len(partial.errors) == 2
                assert all("credentials_wrong:" in error for error in partial.errors)
                assert set(partial_records) == {"failed"}
                assert third.failed_count == 0
                assert third.staged_count == 2
                assert third.errors == []
                assert len(fetcher.calls) == 8

                records = list(
                    (await session.execute(select(StagedAttachment))).scalars()
                )
                assert len(records) == 2
                assert {record.status for record in records} == {"staged"}

        await engine.dispose()

    async def test_synthetic_attachment_id(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        """Web-fetch uses 'web_fetch_{message_id}' as the synthetic attachment ID."""
        engine, session_factory = await _create_test_session()
        mock_registry = _FetcherRegistry()
        mock_registry.register(_MockFetcher())

        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            message = _web_fetch_message("msg-synth-test")

            with patch("ccas.ingestor.fetcher.fetcher_registry", mock_registry):
                outcome = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

            assert outcome is not None
            assert outcome.disposition == StagingDisposition.STAGED

            stmt = select(StagedAttachment)
            result = await session.execute(stmt)
            record = result.scalar_one()
            assert record.gmail_attachment_id == "web_fetch_msg-synth-test"

        await engine.dispose()

    async def test_dedup_skips_second_call(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        """Calling _process_web_fetch twice for the same message skips the second."""
        engine, session_factory = await _create_test_session()
        mock_registry = _FetcherRegistry()
        mock_registry.register(_MockFetcher())

        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            message = _web_fetch_message("msg-dedup")

            with patch("ccas.ingestor.fetcher.fetcher_registry", mock_registry):
                outcome1 = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

                outcome2 = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

            assert outcome1 is not None
            assert outcome1.disposition == StagingDisposition.STAGED
            assert outcome2 is not None
            assert outcome2.disposition == StagingDisposition.SKIPPED

            stmt = select(StagedAttachment)
            result = await session.execute(stmt)
            records = list(result.scalars().all())
            assert len(records) == 1

        await engine.dispose()

    async def test_no_fetcher_registered_skips(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        """When no fetcher is registered for the bank, nothing happens."""
        engine, session_factory = await _create_test_session()
        empty_registry = _FetcherRegistry()

        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            message = _web_fetch_message()

            with patch("ccas.ingestor.fetcher.fetcher_registry", empty_registry):
                outcome = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

            assert outcome is None

        await engine.dispose()

    async def test_writes_pdf_to_staging_dir(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        """PDF bytes are written to the staging directory."""
        engine, session_factory = await _create_test_session()
        mock_registry = _FetcherRegistry()
        mock_registry.register(_MockFetcher())

        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            message = _web_fetch_message("msg-write-test")

            with patch("ccas.ingestor.fetcher.fetcher_registry", mock_registry):
                outcome = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

            assert outcome is not None
            assert outcome.disposition == StagingDisposition.STAGED

            # Verify a PDF file was written
            pdf_files = list(tmp_path.rglob("*.pdf"))
            assert len(pdf_files) == 1
            assert pdf_files[0].read_bytes() == _FAKE_PDF

        await engine.dispose()

    async def test_retry_does_not_delete_newly_written_file(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        """Force retry to the same path must not delete the newly written PDF."""
        engine, session_factory = await _create_test_session()
        mock_registry = _FetcherRegistry()
        mock_registry.register(_MockFetcher())

        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            message = _web_fetch_message("msg-retry-nodelete")

            # First call: stage the file
            with patch("ccas.ingestor.fetcher.fetcher_registry", mock_registry):
                await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

            # Second call with force=True: retry to the exact same path

            with patch("ccas.ingestor.fetcher.fetcher_registry", mock_registry):
                second_outcome = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                    force=True,
                )

            # File must still exist on disk after retry
            pdf_files = list(tmp_path.rglob("*.pdf"))
            assert len(pdf_files) == 1
            assert pdf_files[0].read_bytes() == _FAKE_PDF
            assert second_outcome is not None
            assert second_outcome.disposition == StagingDisposition.STAGED

        await engine.dispose()


class _RecordNotFoundFetcher(BankFetcher):
    """Mock fetcher that simulates FUBON record_not_found (expired link)."""

    @property
    def bank_code(self) -> str:
        return "MOCKBANK"

    def can_fetch(self, html_body: str) -> bool:
        return bool(html_body)

    def fetch_pdf(self, html_body: str, credentials: dict[str, str]) -> bytes:
        from ccas.ingestor.fetcher.base import FetchError

        raise FetchError(
            "MOCKBANK",
            "record_not_found: doLogin msg='查無資料'",
        )


class _GenericFailureFetcher(BankFetcher):
    """Mock fetcher that fails with a non-expired error."""

    @property
    def bank_code(self) -> str:
        return "MOCKBANK"

    def can_fetch(self, html_body: str) -> bool:
        return bool(html_body)

    def fetch_pdf(self, html_body: str, credentials: dict[str, str]) -> bytes:
        from ccas.ingestor.fetcher.base import FetchError

        raise FetchError("MOCKBANK", "captcha_retry_exhausted: 7 attempts failed")


class TestFetchExpiredStatus:
    """Web-fetch failure path: record_not_found → status=fetch_expired."""

    async def test_record_not_found_creates_fetch_expired_record(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        engine, session_factory = await _create_test_session()
        mock_registry = _FetcherRegistry()
        mock_registry.register(_RecordNotFoundFetcher())

        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            message = _web_fetch_message("msg-expired-001")

            with patch("ccas.ingestor.fetcher.fetcher_registry", mock_registry):
                outcome = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

            stmt = select(StagedAttachment).where(
                StagedAttachment.gmail_message_id == "msg-expired-001"
            )
            record = (await session.execute(stmt)).scalar_one()
            assert record.status == "fetch_expired"
            assert record.error_reason is not None
            assert "fetch_expired" in record.error_reason
            assert outcome is not None
            assert outcome.disposition == StagingDisposition.SKIPPED
            assert outcome.error_message is None

        await engine.dispose()

    async def test_other_failure_still_creates_failed_record(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        engine, session_factory = await _create_test_session()
        mock_registry = _FetcherRegistry()
        mock_registry.register(_GenericFailureFetcher())

        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            message = _web_fetch_message("msg-generic-fail")

            with patch("ccas.ingestor.fetcher.fetcher_registry", mock_registry):
                outcome = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    message,
                    str(tmp_path),
                    settings,
                )

            assert outcome is not None
            assert outcome.disposition == StagingDisposition.FAILED

            stmt = select(StagedAttachment).where(
                StagedAttachment.gmail_message_id == "msg-generic-fail"
            )
            record = (await session.execute(stmt)).scalar_one()
            assert record.status == "failed"
            assert "captcha_retry_exhausted" in (record.error_reason or "")

        await engine.dispose()

    async def test_retry_upgrades_failed_to_fetch_expired(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        """既有 failed 記錄若重試再遇 record_not_found，應升級為 fetch_expired。"""
        engine, session_factory = await _create_test_session()
        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            # 先用 generic failure 建立 failed 記錄
            reg1 = _FetcherRegistry()
            reg1.register(_GenericFailureFetcher())
            with patch("ccas.ingestor.fetcher.fetcher_registry", reg1):
                await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    _web_fetch_message("msg-retry"),
                    str(tmp_path),
                    settings,
                )

            # 再用 record_not_found 重試（is_failed_retry path）
            reg2 = _FetcherRegistry()
            reg2.register(_RecordNotFoundFetcher())
            with patch("ccas.ingestor.fetcher.fetcher_registry", reg2):
                await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    _web_fetch_message("msg-retry"),
                    str(tmp_path),
                    settings,
                )

            stmt = select(StagedAttachment).where(
                StagedAttachment.gmail_message_id == "msg-retry"
            )
            record = (await session.execute(stmt)).scalar_one()
            assert record.status == "fetch_expired"
            assert "fetch_expired" in (record.error_reason or "")

        await engine.dispose()

    async def test_fetch_expired_not_auto_retried(
        self, tmp_path: Path, ingestion_settings_factory
    ):
        """status='fetch_expired' 的紀錄下次 ingest 應跳過（不走 is_failed_retry）。"""
        engine, session_factory = await _create_test_session()
        settings = ingestion_settings_factory(
            ingest_lookback_days=120,
            staging_dir=str(tmp_path),
            bank_credential_overrides=_TEST_BANK_CREDENTIALS,
        )

        async with session_factory() as session:
            reg_expire = _FetcherRegistry()
            reg_expire.register(_RecordNotFoundFetcher())
            with patch("ccas.ingestor.fetcher.fetcher_registry", reg_expire):
                await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    _web_fetch_message("msg-no-retry"),
                    str(tmp_path),
                    settings,
                )

            # 第二次使用 success fetcher，若不當重試會變 staged
            reg_ok = _FetcherRegistry()
            reg_ok.register(_MockFetcher())

            with patch("ccas.ingestor.fetcher.fetcher_registry", reg_ok):
                second_outcome = await _process_web_fetch(
                    session,
                    "MOCKBANK",
                    _web_fetch_message("msg-no-retry"),
                    str(tmp_path),
                    settings,
                )

            stmt = select(StagedAttachment).where(
                StagedAttachment.gmail_message_id == "msg-no-retry"
            )
            record = (await session.execute(stmt)).scalar_one()
            # 應保留 fetch_expired，不被重新下載覆蓋
            assert record.status == "fetch_expired"
            assert second_outcome is not None
            assert second_outcome.disposition == StagingDisposition.SKIPPED

        await engine.dispose()
