"""``ccas.ingestor.job`` 的單元測試。

聚焦既有測試未涵蓋的區塊：

* ``_fetch_active_banks`` 的 DB 過濾鏈。
* ``_build_gmail_query`` 的日期子句組合。
* ``lifecycle.cleanup_staged_file`` 的逃逸防護與刪檔。
* ``_process_attachment`` 的黑名單跳過。
* ``_process_web_fetch`` 的完整 web-fetch 流程（成功 / 重試 / 過期 / 失敗）。
* ``run_ingestion_job`` 的無啟用銀行、搜尋失敗、結果彙整與 rollback 分支。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ccas.ingestor.fetcher.base import BankFetcher, FetchLinkExpiredError
from ccas.ingestor.gmail_client import GmailAttachmentMeta, GmailMessage
from ccas.ingestor.job import (
    _build_gmail_query,
    _fetch_active_banks,
    _process_attachment,
    _process_web_fetch,
    run_ingestion_job,
)
from ccas.ingestor.lifecycle import (
    StagingDisposition,
    StagingResult,
    cleanup_staged_file,
)
from ccas.shared.pipeline_types import PipelineOptions
from ccas.storage.models import BankConfig, BankSettings, Base
from tests.fake_write_transaction import fake_write_transaction


# --------------------------------------------------------------------------- #
# Shared fakes / fixtures
# --------------------------------------------------------------------------- #
class FakeFetcher(BankFetcher):
    """測試用 ``BankFetcher`` 假件，繼承 ABC 以符合 nominal typing。"""

    def __init__(
        self,
        *,
        can: bool = True,
        pdf: bytes = b"%PDF-1.4 fake",
        error: Exception | None = None,
    ) -> None:
        self._can = can
        self._pdf = pdf
        self._error = error

    @property
    def bank_code(self) -> str:
        return "FUBON"

    def can_fetch(self, html_body: str) -> bool:
        return self._can

    def fetch_pdf(self, html_body: str, credentials: dict[str, str]) -> bytes:
        if self._error is not None:
            raise self._error
        return self._pdf


@pytest.fixture
def web_message() -> GmailMessage:
    return GmailMessage(
        message_id="web-msg-1",
        message_date=datetime(2026, 3, 15),
        pdf_attachments=(),
        html_body="<html>fubon statement</html>",
    )


async def _make_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


# --------------------------------------------------------------------------- #
# _fetch_active_banks
# --------------------------------------------------------------------------- #
class TestFetchActiveBanks:
    async def test_filters_inactive_empty_filter_and_disabled(self) -> None:
        """只回傳實際啟用且 gmail_filter 非空的銀行。"""
        engine, factory = await _make_db()
        async with factory() as session:
            session.add_all(
                [
                    BankConfig(
                        bank_code="CTBC",
                        bank_name="CTBC",
                        gmail_filter="from:ctbc",
                        is_active=True,
                    ),
                    BankConfig(
                        bank_code="FUBON",
                        bank_name="Fubon",
                        gmail_filter="from:fubon",
                        is_active=True,
                    ),
                    BankConfig(
                        bank_code="EMPTY",
                        bank_name="Empty",
                        gmail_filter="",
                        is_active=True,
                    ),
                    BankConfig(
                        bank_code="OFF",
                        bank_name="Off",
                        gmail_filter="from:off",
                        is_active=False,
                    ),
                    # FUBON 被 bank_settings.enabled=False 停用。
                    BankSettings(code="FUBON", enabled=False),
                ]
            )
            await session.commit()

            banks = await _fetch_active_banks(session, None)
            codes = {b.bank_code for b in banks}
            assert codes == {"CTBC"}
        await engine.dispose()

    async def test_bank_code_option_narrows_result(self) -> None:
        """options.bank_code 僅回傳該銀行。"""
        engine, factory = await _make_db()
        async with factory() as session:
            session.add_all(
                [
                    BankConfig(
                        bank_code="CTBC",
                        bank_name="CTBC",
                        gmail_filter="from:ctbc",
                        is_active=True,
                    ),
                    BankConfig(
                        bank_code="ESUN",
                        bank_name="ESun",
                        gmail_filter="from:esun",
                        is_active=True,
                    ),
                ]
            )
            await session.commit()

            banks = await _fetch_active_banks(
                session, PipelineOptions(bank_code="ESUN")
            )
            assert [b.bank_code for b in banks] == ["ESUN"]
        await engine.dispose()

    async def test_empty_directory(self) -> None:
        engine, factory = await _make_db()
        async with factory() as session:
            result = await _fetch_active_banks(session)
            assert result == []
        await engine.dispose()


# --------------------------------------------------------------------------- #
# _build_gmail_query
# --------------------------------------------------------------------------- #
class TestBuildGmailQuery:
    def test_no_options_uses_configured_lookback(self) -> None:
        assert (
            _build_gmail_query(
                "from:ctbc",
                None,
                lookback_days=120,
                today=date(2026, 12, 7),
            )
            == "from:ctbc after:2026/08/09"
        )

    def test_no_date_clause_returns_base(self) -> None:
        assert (
            _build_gmail_query("from:ctbc", PipelineOptions(), lookback_days=0)
            == "from:ctbc"
        )

    def test_appends_date_clause(self) -> None:
        result = _build_gmail_query(
            "from:ctbc",
            PipelineOptions(year=2026, month=3),
            lookback_days=120,
        )
        assert result == "from:ctbc after:2026/02/28 before:2026/04/01"


# --------------------------------------------------------------------------- #
# lifecycle.cleanup_staged_file
# --------------------------------------------------------------------------- #
class TestCleanupStagedFile:
    async def test_none_path_is_noop(self) -> None:
        with patch("ccas.ingestor.lifecycle.resolve_staged_path") as mock_resolve:
            await cleanup_staged_file("/staging", None)
            mock_resolve.assert_not_called()

    async def test_escape_path_logs_warning_and_skips(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with (
            patch(
                "ccas.ingestor.lifecycle.resolve_staged_path",
                side_effect=ValueError("escape"),
            ),
            caplog.at_level(logging.WARNING, logger="ccas.ingestor.lifecycle"),
        ):
            await cleanup_staged_file("/staging", "../../etc/passwd")
        assert "逃逸" in caplog.text

    async def test_existing_file_is_unlinked(self, tmp_path) -> None:
        target = tmp_path / "old.pdf"
        target.write_bytes(b"stale")
        with patch("ccas.ingestor.lifecycle.resolve_staged_path", return_value=target):
            await cleanup_staged_file(str(tmp_path), "old.pdf")
        assert not target.exists()

    async def test_missing_file_is_noop(self, tmp_path) -> None:
        target = tmp_path / "ghost.pdf"
        with patch("ccas.ingestor.lifecycle.resolve_staged_path", return_value=target):
            # 不存在 → 不應 raise。
            await cleanup_staged_file(str(tmp_path), "ghost.pdf")
        assert not target.exists()


# --------------------------------------------------------------------------- #
# _process_attachment: blacklist skip
# --------------------------------------------------------------------------- #
class TestProcessAttachmentBlacklist:
    @patch("ccas.ingestor.job.should_skip_attachment", return_value=True)
    @patch("ccas.ingestor.job.stage_source", new_callable=AsyncMock)
    async def test_blacklisted_filename_is_skipped(self, mock_stage, mock_skip) -> None:
        attachment = GmailAttachmentMeta(
            message_id="m1",
            attachment_id="a1",
            filename="ad-banner.pdf",
            message_date=datetime(2026, 3, 15),
            size=10,
        )
        result = await _process_attachment(
            AsyncMock(), MagicMock(), "CTBC", attachment, "/staging"
        )
        assert result.disposition == StagingDisposition.SKIPPED
        # 命中黑名單即返回，不查 DB。
        mock_stage.assert_not_awaited()


# --------------------------------------------------------------------------- #
# _process_web_fetch
# --------------------------------------------------------------------------- #
class TestProcessWebFetch:
    @pytest.fixture(autouse=True)
    def _mock_session_write_transaction(self):
        with patch("ccas.ingestor.lifecycle.write_transaction", fake_write_transaction):
            yield

    async def test_no_fetcher_returns_none(self, web_message) -> None:
        result = await _process_web_fetch(
            AsyncMock(), "FUBON", web_message, "/staging", MagicMock(), fetcher=None
        )
        assert result is None

    async def test_cannot_fetch_returns_none(self, web_message) -> None:
        result = await _process_web_fetch(
            AsyncMock(),
            "FUBON",
            web_message,
            "/staging",
            MagicMock(),
            fetcher=FakeFetcher(can=False),
        )
        assert result is None

    @patch("ccas.ingestor.lifecycle.backfill_part_id", new_callable=AsyncMock)
    @patch("ccas.ingestor.lifecycle.find_existing_staged", new_callable=AsyncMock)
    async def test_existing_staged_not_force_is_skipped(
        self, mock_find, mock_backfill, web_message
    ) -> None:
        # Only a row without a part id still needs the backfill write.
        existing = MagicMock(ignored_at=None, status="staged", gmail_part_id=None)
        mock_find.return_value = existing
        session = AsyncMock()
        result = await _process_web_fetch(
            session,
            "FUBON",
            web_message,
            "/staging",
            MagicMock(),
            fetcher=FakeFetcher(),
        )
        assert result is not None
        assert result.disposition == StagingDisposition.SKIPPED
        session.commit.assert_awaited_once()
        mock_backfill.assert_awaited_once()

    @patch(
        "ccas.ingestor.lifecycle.staged_path_for_storage",
        return_value="new/stored.pdf",
    )
    @patch("ccas.ingestor.lifecycle.atomic_write_bytes")
    @patch("ccas.ingestor.lifecycle.build_staged_path")
    @patch("ccas.ingestor.lifecycle.create_staged_record", new_callable=AsyncMock)
    @patch("ccas.ingestor.lifecycle.find_existing_staged", new_callable=AsyncMock)
    @patch("ccas.ingestor.job.resolve_bank_credential", new_callable=AsyncMock)
    async def test_success_creates_staged_record(
        self,
        mock_cred,
        mock_find,
        mock_create,
        mock_build,
        mock_write,
        mock_storage,
        web_message,
    ) -> None:
        mock_cred.return_value = ""
        mock_find.return_value = None
        mock_path = MagicMock()
        mock_path.parent = MagicMock()
        mock_build.return_value = mock_path

        session = AsyncMock()
        result = await _process_web_fetch(
            session,
            "FUBON",
            web_message,
            "/staging",
            MagicMock(),
            fetcher=FakeFetcher(pdf=b"%PDF data"),
        )

        assert result is not None
        assert result.disposition == StagingDisposition.STAGED
        session.commit.assert_awaited_once()
        mock_create.assert_awaited_once()
        assert mock_create.call_args.kwargs["source_type"] == "web_fetch"

    @patch("ccas.ingestor.lifecycle.cleanup_staged_file", new_callable=AsyncMock)
    @patch(
        "ccas.ingestor.lifecycle.staged_path_for_storage",
        return_value="new/stored.pdf",
    )
    @patch("ccas.ingestor.lifecycle.atomic_write_bytes")
    @patch("ccas.ingestor.lifecycle.build_staged_path")
    @patch("ccas.ingestor.lifecycle.delete_staged_record", new_callable=AsyncMock)
    @patch("ccas.ingestor.lifecycle.create_staged_record", new_callable=AsyncMock)
    @patch("ccas.ingestor.lifecycle.find_existing_staged", new_callable=AsyncMock)
    @patch("ccas.ingestor.job.resolve_bank_credential", new_callable=AsyncMock)
    async def test_failed_retry_replaces_and_cleans_old_path_after_commit(
        self,
        mock_cred,
        mock_find,
        mock_create,
        mock_delete,
        mock_build,
        mock_write,
        mock_storage,
        mock_cleanup,
        web_message,
    ) -> None:
        mock_cred.return_value = ""
        existing = MagicMock(
            ignored_at=None, status="failed", staged_path="old/stored.pdf"
        )
        mock_find.return_value = existing
        mock_path = MagicMock()
        mock_path.parent = MagicMock()
        mock_build.return_value = mock_path

        session = AsyncMock()
        result = await _process_web_fetch(
            session,
            "FUBON",
            web_message,
            "/staging",
            MagicMock(),
            fetcher=FakeFetcher(),
        )

        assert result is not None
        assert result.disposition == StagingDisposition.STAGED
        session.commit.assert_awaited_once()
        mock_delete.assert_awaited_once()
        mock_cleanup.assert_awaited_once_with("/staging", "old/stored.pdf")

    @patch("ccas.ingestor.lifecycle.create_staged_record", new_callable=AsyncMock)
    @patch("ccas.ingestor.lifecycle.find_existing_staged", new_callable=AsyncMock)
    @patch("ccas.ingestor.job.resolve_bank_credential", new_callable=AsyncMock)
    async def test_expired_link_sets_fetch_expired(
        self,
        mock_cred,
        mock_find,
        mock_create,
        web_message,
    ) -> None:
        mock_cred.return_value = ""
        mock_find.return_value = None
        err = FetchLinkExpiredError("FUBON", "serial consumed")

        session = AsyncMock()
        result = await _process_web_fetch(
            session,
            "FUBON",
            web_message,
            "/staging",
            MagicMock(),
            fetcher=FakeFetcher(error=err),
        )

        assert result is not None
        assert result.disposition == StagingDisposition.SKIPPED
        session.commit.assert_awaited_once()
        mock_create.assert_awaited_once()
        assert mock_create.call_args.kwargs["status"].value == "fetch_expired"

    @patch("ccas.ingestor.lifecycle.create_staged_record", new_callable=AsyncMock)
    @patch("ccas.ingestor.lifecycle.find_existing_staged", new_callable=AsyncMock)
    @patch("ccas.ingestor.job.resolve_bank_credential", new_callable=AsyncMock)
    async def test_generic_failure_creates_failed_record(
        self,
        mock_cred,
        mock_find,
        mock_create,
        web_message,
    ) -> None:
        mock_cred.return_value = ""
        mock_find.return_value = None

        session = AsyncMock()
        result = await _process_web_fetch(
            session,
            "FUBON",
            web_message,
            "/staging",
            MagicMock(),
            fetcher=FakeFetcher(error=RuntimeError("record_not_found: unrelated")),
        )

        assert result is not None
        assert result.disposition == StagingDisposition.FAILED
        assert result.error_message is not None
        assert "Web-fetch 失敗" in result.error_message
        session.commit.assert_awaited_once()
        mock_create.assert_awaited_once()
        assert mock_create.call_args.kwargs["status"].value == "failed"

    @patch(
        "ccas.ingestor.lifecycle.update_staged_record_failure",
        new_callable=AsyncMock,
    )
    @patch("ccas.ingestor.lifecycle.find_existing_staged", new_callable=AsyncMock)
    @patch("ccas.ingestor.job.resolve_bank_credential", new_callable=AsyncMock)
    async def test_failure_with_existing_updates_record(
        self,
        mock_cred,
        mock_find,
        mock_update,
        web_message,
    ) -> None:
        mock_cred.return_value = ""
        existing = MagicMock(
            ignored_at=None, status="failed", staged_path="old/stored.pdf"
        )
        mock_find.return_value = existing

        session = AsyncMock()
        result = await _process_web_fetch(
            session,
            "FUBON",
            web_message,
            "/staging",
            MagicMock(),
            fetcher=FakeFetcher(error=RuntimeError("record_not_found: unrelated")),
        )

        assert result is not None
        assert result.disposition == StagingDisposition.FAILED
        mock_update.assert_awaited_once()
        session.commit.assert_awaited_once()


# --------------------------------------------------------------------------- #
# run_ingestion_job orchestration
# --------------------------------------------------------------------------- #
class TestRunIngestionJob:
    async def test_injected_fetcher_receives_only_declared_credentials(
        self, web_message, tmp_path, ingestion_settings_factory
    ) -> None:
        settings = ingestion_settings_factory(
            staging_dir=str(tmp_path), ingest_lookback_days=120
        )
        bank = MagicMock(bank_code="OTHER", gmail_filter="from:other")
        fetcher = MagicMock(spec=BankFetcher)
        fetcher.required_credential_keys = ("USER_NAME",)
        fetcher.fetch_pdf.return_value = b"%PDF-test"
        engine, factory = await _make_db()
        with (
            patch("ccas.ingestor.job.get_settings", return_value=settings),
            patch("ccas.ingestor.job.load_credentials"),
            patch("ccas.ingestor.job.build_gmail_service"),
            patch("ccas.ingestor.job._fetch_active_banks", return_value=[bank]),
            patch("ccas.ingestor.job.search_messages", return_value=[web_message]),
            patch(
                "ccas.ingestor.job.resolve_bank_credential", return_value="alice"
            ) as resolve,
        ):
            async with factory() as session:
                summary = await run_ingestion_job(
                    session, fetcher_lookup={"OTHER": fetcher}.get
                )
        await engine.dispose()
        assert summary.staged_count == 1
        resolve.assert_awaited_once_with(session, settings, "OTHER", "USER_NAME")
        fetcher.fetch_pdf.assert_called_once_with(
            web_message.html_body, {"user_name": "alice"}
        )

    @pytest.mark.parametrize("lookback_days", [23, 0])
    async def test_unscoped_search_uses_configured_lookback_days(
        self, lookback_days: int, ingestion_settings_factory
    ) -> None:
        # Keep the lookback explicit for both parametrized search windows.
        fixed_today = date(2026, 12, 7)
        settings = ingestion_settings_factory(
            ingest_lookback_days=lookback_days,
            gmail_credentials_path="credentials.json",
            gmail_token_path="token.json",
            staging_dir="/staging",
        )
        bank = MagicMock(bank_code="CTBC", gmail_filter="from:ctbc")
        search_messages = MagicMock(return_value=[])
        with (
            patch("ccas.shared.pipeline_types.date") as mock_date,
            patch("ccas.ingestor.job.get_settings", return_value=settings),
            patch("ccas.ingestor.job.load_credentials", return_value=MagicMock()),
            patch("ccas.ingestor.job.build_gmail_service", return_value=MagicMock()),
            patch(
                "ccas.ingestor.job._fetch_active_banks",
                new=AsyncMock(return_value=[bank]),
            ),
            patch("ccas.ingestor.job.search_messages", new=search_messages),
        ):
            mock_date.today.return_value = fixed_today
            await run_ingestion_job(
                AsyncMock(), options=PipelineOptions(), reporter=None
            )

        expected_query = {
            23: "from:ctbc after:2026/11/14",
            0: "from:ctbc",
        }[lookback_days]
        assert search_messages.call_args.args[1] == expected_query

    async def test_no_active_banks_reports_and_returns(self) -> None:
        """無啟用銀行 → 記錄警告、emit total=0、提早返回（reporter=None 走 Noop）。"""
        session = AsyncMock()
        with (
            patch("ccas.ingestor.job.load_credentials", return_value=MagicMock()),
            patch("ccas.ingestor.job.build_gmail_service", return_value=MagicMock()),
            patch(
                "ccas.ingestor.job._fetch_active_banks",
                new=AsyncMock(return_value=[]),
            ),
        ):
            summary = await run_ingestion_job(session, options=None, reporter=None)

        assert summary.banks_processed == 0
        assert any("未找到任何啟用的銀行設定" in e for e in summary.errors)

    async def test_search_failure_is_recorded_and_continues(self) -> None:
        """Gmail 搜尋拋錯時記錄錯誤並繼續（不中止 batch）。"""
        session = AsyncMock()
        bank = MagicMock(bank_code="CTBC", gmail_filter="from:ctbc")
        with (
            patch("ccas.ingestor.job.load_credentials", return_value=MagicMock()),
            patch("ccas.ingestor.job.build_gmail_service", return_value=MagicMock()),
            patch(
                "ccas.ingestor.job._fetch_active_banks",
                new=AsyncMock(return_value=[bank]),
            ),
            patch(
                "ccas.ingestor.job.search_messages",
                side_effect=RuntimeError("gmail down"),
            ),
        ):
            summary = await run_ingestion_job(session, options=None, reporter=None)

        assert summary.banks_processed == 1
        assert summary.messages_found == 0
        assert any("Gmail 搜尋失敗" in e for e in summary.errors)

    async def test_source_results_are_aggregated_into_summary(self) -> None:
        """每個來源結果由 job 統計，不再由來源 helper 直接改 summary。"""
        session = AsyncMock()
        bank = MagicMock(bank_code="CTBC", gmail_filter="from:ctbc")
        attachment_message = MagicMock(
            pdf_attachments=[MagicMock(filename="s.pdf")], html_body=None
        )
        web_message = MagicMock(pdf_attachments=[], html_body="<html>statement</html>")
        process_attachment = AsyncMock(
            return_value=StagingResult(StagingDisposition.STAGED)
        )
        process_web_fetch = AsyncMock(
            return_value=StagingResult(
                StagingDisposition.FAILED,
                "Web-fetch failed for test fixture",
            )
        )
        with (
            patch("ccas.ingestor.job.load_credentials", return_value=MagicMock()),
            patch("ccas.ingestor.job.build_gmail_service", return_value=MagicMock()),
            patch(
                "ccas.ingestor.job._fetch_active_banks",
                new=AsyncMock(return_value=[bank]),
            ),
            patch(
                "ccas.ingestor.job.search_messages",
                return_value=[attachment_message, web_message],
            ),
            patch("ccas.ingestor.job._process_attachment", new=process_attachment),
            patch("ccas.ingestor.job._process_web_fetch", new=process_web_fetch),
        ):
            summary = await run_ingestion_job(session, options=None, reporter=None)

        process_attachment.assert_awaited_once()
        process_web_fetch.assert_awaited_once()
        assert summary.banks_processed == 1
        assert summary.staged_count == 1
        assert summary.failed_count == 1
        assert summary.errors == ["Web-fetch failed for test fixture"]

    async def test_attachment_item_failure_triggers_rollback(self) -> None:
        """_process_attachment 拋錯 → rollback 並繼續。"""
        session = AsyncMock()
        bank = MagicMock(bank_code="CTBC", gmail_filter="from:ctbc")
        msg = MagicMock(pdf_attachments=[MagicMock(filename="s.pdf")], html_body=None)
        with (
            patch("ccas.ingestor.job.load_credentials", return_value=MagicMock()),
            patch("ccas.ingestor.job.build_gmail_service", return_value=MagicMock()),
            patch(
                "ccas.ingestor.job._fetch_active_banks",
                new=AsyncMock(return_value=[bank]),
            ),
            patch("ccas.ingestor.job.search_messages", return_value=[msg]),
            patch(
                "ccas.ingestor.job._process_attachment",
                new=AsyncMock(side_effect=RuntimeError("kaboom")),
            ),
        ):
            await run_ingestion_job(session, options=None, reporter=None)

        session.rollback.assert_awaited_once()

    async def test_web_fetch_item_failure_triggers_rollback(self) -> None:
        """_process_web_fetch 拋錯 → rollback 並繼續。"""
        session = AsyncMock()
        bank = MagicMock(bank_code="FUBON", gmail_filter="from:fubon")
        msg = MagicMock(pdf_attachments=[], html_body="<html>fubon</html>")
        with (
            patch("ccas.ingestor.job.load_credentials", return_value=MagicMock()),
            patch("ccas.ingestor.job.build_gmail_service", return_value=MagicMock()),
            patch(
                "ccas.ingestor.job._fetch_active_banks",
                new=AsyncMock(return_value=[bank]),
            ),
            patch("ccas.ingestor.job.search_messages", return_value=[msg]),
            patch(
                "ccas.ingestor.job._process_web_fetch",
                new=AsyncMock(side_effect=RuntimeError("kaboom")),
            ),
        ):
            await run_ingestion_job(session, options=None, reporter=None)

        session.rollback.assert_awaited_once()

    async def test_credentials_and_service_run_in_worker_thread(self) -> None:
        """load_credentials 與 build_gmail_service 經 asyncio.to_thread 執行。"""
        import threading

        loop_thread = threading.current_thread().ident
        observed_threads: list[int | None] = []

        def _fake_load(*_args, **_kwargs):
            observed_threads.append(threading.current_thread().ident)
            return MagicMock()

        def _fake_build(_creds):
            observed_threads.append(threading.current_thread().ident)
            return MagicMock()

        with (
            patch("ccas.ingestor.job.load_credentials", side_effect=_fake_load),
            patch("ccas.ingestor.job.build_gmail_service", side_effect=_fake_build),
            patch(
                "ccas.ingestor.job._fetch_active_banks",
                new=AsyncMock(return_value=[]),
            ),
        ):
            await run_ingestion_job(AsyncMock(), options=None, reporter=None)

        assert len(observed_threads) == 2
        assert all(tid != loop_thread for tid in observed_threads)
