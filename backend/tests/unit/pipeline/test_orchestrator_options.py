"""Pipeline orchestrator options forwarding tests.

Verifies that PipelineOptions are correctly passed to ingestion and parse stages.
"""

from unittest.mock import ANY, AsyncMock, patch

import pytest

from ccas.bot.job import NotifySummary
from ccas.classifier.job import ClassifySummary
from ccas.decryptor.job import DecryptionSummary
from ccas.ingestor.job import IngestionSummary
from ccas.parser.job import ParseSummary
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.orchestrator import run_pipeline


@pytest.fixture
def mock_session():
    return AsyncMock()


def _patch_all_stages():
    """Patch all 5 pipeline stages with return_value mocks."""
    return (
        patch(
            "ccas.pipeline.orchestrator.run_ingestion_job",
            new_callable=AsyncMock,
            return_value=IngestionSummary(),
        ),
        patch(
            "ccas.pipeline.orchestrator.run_decryption_job",
            new_callable=AsyncMock,
            return_value=DecryptionSummary(),
        ),
        patch(
            "ccas.pipeline.orchestrator.run_parse_job",
            new_callable=AsyncMock,
            return_value=ParseSummary(),
        ),
        patch(
            "ccas.pipeline.orchestrator.run_classify_job",
            new_callable=AsyncMock,
            return_value=ClassifySummary(
                classified_count=0, skipped_count=0, total_count=0
            ),
        ),
    )


def _notify_mock() -> AsyncMock:
    """Injectable notify stage（orchestrator 已不 import bot；改由呼叫端注入）。"""
    return AsyncMock(return_value=NotifySummary())


class TestOptionsForwarding:
    async def test_options_passed_to_ingest_and_parse(
        self, mock_session, pipeline_lease
    ):
        options = PipelineOptions(force=True, bank_code="CTBC")

        p_ingest, p_decrypt, p_parse, p_classify = _patch_all_stages()
        with p_ingest as m_ingest, p_decrypt, p_parse as m_parse, p_classify:
            await run_pipeline(
                mock_session, options, notify_job=_notify_mock(), lease=pipeline_lease
            )

            m_ingest.assert_called_once_with(mock_session, options, reporter=ANY)
            m_parse.assert_called_once_with(mock_session, options, reporter=ANY)

    async def test_none_options_passed_by_default(self, mock_session, pipeline_lease):
        p_ingest, p_decrypt, p_parse, p_classify = _patch_all_stages()
        with p_ingest as m_ingest, p_decrypt, p_parse as m_parse, p_classify:
            await run_pipeline(
                mock_session, notify_job=_notify_mock(), lease=pipeline_lease
            )

            m_ingest.assert_called_once_with(mock_session, None, reporter=ANY)
            m_parse.assert_called_once_with(mock_session, None, reporter=ANY)

    async def test_decrypt_receives_options(self, mock_session, pipeline_lease):
        """Decrypt should receive options for bank/date filtering."""
        options = PipelineOptions(force=True, bank_code="CTBC")

        p_ingest, p_decrypt, p_parse, p_classify = _patch_all_stages()
        with (
            p_ingest,
            p_decrypt as m_dec,
            p_parse,
            p_classify,
        ):
            await run_pipeline(
                mock_session, options, notify_job=_notify_mock(), lease=pipeline_lease
            )

            m_dec.assert_called_once_with(mock_session, options, reporter=ANY)

    async def test_classify_notify_unaffected(self, mock_session, pipeline_lease):
        """Classify and notify should NOT receive options."""
        options = PipelineOptions(force=True)

        p_ingest, p_decrypt, p_parse, p_classify = _patch_all_stages()
        m_ntf = _notify_mock()
        with (
            p_ingest,
            p_decrypt,
            p_parse,
            p_classify as m_cls,
        ):
            await run_pipeline(
                mock_session, options, notify_job=m_ntf, lease=pipeline_lease
            )

            m_cls.assert_called_once_with(mock_session, reporter=ANY)
            m_ntf.assert_called_once_with(mock_session, reporter=ANY)
