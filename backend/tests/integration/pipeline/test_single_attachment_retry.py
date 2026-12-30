"""Exercise single retry through real staging, decrypt and parser intake."""

from datetime import datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pikepdf
import pytest
from sqlalchemy import select

from ccas.ingestor.fetcher.base import CredentialsNotConfiguredError
from ccas.ingestor.gmail_client import GmailAttachmentMeta, GmailMessage
from ccas.parser.intake import ParserIntake
from ccas.parser.registry import _ParserRegistry
from ccas.pipeline.lifecycle import RunLifecycle
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.orchestrator import run_pipeline
from ccas.storage.models import Bill, StagedAttachment
from ccas.storage.statement_pdfs import (
    is_plaintext_statement_pdf,
    is_statement_pdf_ciphertext,
    write_statement_pdf,
)
from tests.conftest import build_test_settings
from tests.unit.parser.test_intake import (
    FakeCannotParseParser,
    FakeOcrFallback,
    FakeParser,
    _make_parse_result,
)


def _stored_files(staging_dir):
    return [p.read_bytes() for p in staging_dir.rglob("*") if p.is_file()]


def _pdf(locked):
    out = BytesIO()
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(
            out,
            encryption=pikepdf.Encryption(owner="owner", user="secret")
            if locked
            else False,
        )
    return out.getvalue()


@pytest.fixture
def retry(db_session, tmp_path, monkeypatch, pipeline_lease):
    root = tmp_path / "staging"
    settings = build_test_settings(
        staging_dir=str(root),
        master_key_path=tmp_path / "master.key",
        ingest_lookback_days=120,
    )
    for module in ("ingestor.job", "decryptor.job", "parser.intake"):
        monkeypatch.setattr(f"ccas.{module}.get_settings", lambda: settings)
    gmail = MagicMock()
    for name in (
        "load_credentials",
        "build_gmail_service",
        "get_message",
        "download_attachment",
        "search_messages",
        "build_fetcher_registry",
    ):
        monkeypatch.setattr(f"ccas.ingestor.job.{name}", getattr(gmail, name))
    monkeypatch.setattr(
        "ccas.ingestor.job.resolve_bank_credential", AsyncMock(return_value="")
    )
    fetcher = gmail.build_fetcher_registry.return_value.get.return_value
    fetcher.required_credential_keys = ("NATIONAL_ID", "ROC_BIRTHDAY")
    fetcher.fetch_pdf.side_effect = CredentialsNotConfiguredError("FUBON", "missing")

    async def run(
        *,
        legacy=False,
        parts=("1",),
        accept=True,
        locked=False,
        offline=False,
        web=False,
        html="link",
        ignored=False,
        unknown=False,
        with_active_siblings=False,
    ):
        bank = "FUBON" if web else "CTBC"
        now = datetime(2026, 3, 15)
        name = "FUBON_A.pdf" if web else "bill.pdf"
        a = StagedAttachment(
            bank_code=bank,
            gmail_message_id="A",
            gmail_part_id="web:A" if web else None if legacy else "1",
            gmail_attachment_id="old",
            original_filename=name,
            message_date=now,
            status="fetch_credentials_missing" if web else "parse_failed",
            error_reason="previous",
            source_type="web_fetch" if web else "attachment",
            ignored_at=now if ignored else None,
        )
        b = StagedAttachment(
            bank_code="CTBC",
            gmail_message_id="B",
            gmail_part_id="1",
            gmail_attachment_id="other",
            original_filename="other.pdf",
            message_date=now,
            status="parse_failed",
            error_reason="unchanged",
        )
        db_session.add_all([a, b])
        sibling_rows: dict[str, tuple[int, str, Path, bytes]] = {}
        sibling_paths: set[Path] = set()
        if with_active_siblings:
            staged_rel = f"{bank}/sibling-staged.pdf"
            decrypted_rel = f"{bank}/sibling-decrypted.pdf"
            staged_file = root / staged_rel
            decrypted_file = root / decrypted_rel
            staged_file.parent.mkdir(parents=True, exist_ok=True)
            staged_bytes = _pdf(False)
            staged_file.write_bytes(staged_bytes)
            write_statement_pdf(
                decrypted_file, _pdf(False), settings.master_key_manager
            )
            decrypted_bytes = decrypted_file.read_bytes()
            sibling_staged = StagedAttachment(
                bank_code=bank,
                gmail_message_id="S",
                gmail_part_id="1",
                gmail_attachment_id="sib-s",
                original_filename="sibling-staged.pdf",
                message_date=now,
                status="staged",
                staged_path=staged_rel,
            )
            sibling_decrypted = StagedAttachment(
                bank_code=bank,
                gmail_message_id="D",
                gmail_part_id="1",
                gmail_attachment_id="sib-d",
                original_filename="sibling-decrypted.pdf",
                message_date=now,
                status="decrypted",
                staged_path=decrypted_rel,
            )
            db_session.add_all([sibling_staged, sibling_decrypted])
            await db_session.flush()
            sibling_rows = {
                "S": (sibling_staged.id, "staged", staged_file, staged_bytes),
                "D": (
                    sibling_decrypted.id,
                    "decrypted",
                    decrypted_file,
                    decrypted_bytes,
                ),
            }
            sibling_paths = {staged_file, decrypted_file}
        await db_session.commit()
        aid, bid = a.id, b.id
        gmail.get_message.return_value = GmailMessage(
            "A",
            now,
            ()
            if web
            else tuple(
                GmailAttachmentMeta("A", "fresh", name, now, 100, p) for p in parts
            ),
            html if web else None,
        )
        content = _pdf(locked)
        gmail.download_attachment.return_value = content
        if offline:
            gmail.download_attachment.side_effect = OSError("offline")
        registry = _ParserRegistry()
        registry.register(
            FakeParser(bank, "v1", _make_parse_result())
            if accept
            else FakeCannotParseParser(bank, "v1")
        )
        intake = ParserIntake(
            staging_root=str(root),
            master_key_manager=settings.master_key_manager,
            timeout=30,
            registry=registry,
            ocr_fallback=FakeOcrFallback(None, []),
        )
        monkeypatch.setattr("ccas.parser.intake.build_parser_intake", lambda: intake)
        before = _stored_files(root)
        summary = await run_pipeline(
            db_session,
            PipelineOptions(
                bank_code=bank, attachment_id=999 if unknown else aid, to_stage="parse"
            ),
            lease=pipeline_lease,
            notify_job=AsyncMock(),
        )
        gmail.search_messages.assert_not_called()
        if ignored or unknown:
            gmail.get_message.assert_not_called()
        else:
            gmail.get_message.assert_called_once_with(
                gmail.build_gmail_service.return_value, "A"
            )
        db_session.expire_all()
        for sib_id, expected_status, sib_path, expected_bytes in sibling_rows.values():
            sib = await db_session.get_one(StagedAttachment, sib_id)
            assert sib.status == expected_status
            assert sib_path.read_bytes() == expected_bytes
        other = await db_session.get_one(StagedAttachment, bid)
        assert (other.gmail_message_id, other.status, other.error_reason) == (
            "B",
            "parse_failed",
            "unchanged",
        )
        row = (
            await db_session.scalars(
                select(StagedAttachment).where(StagedAttachment.gmail_message_id == "A")
            )
        ).one()
        files = [
            p.read_bytes()
            for p in root.rglob("*")
            if p.is_file() and p not in sibling_paths
        ]
        if offline:
            assert files == before
        if locked:
            assert files == [content]
        else:
            assert all(
                is_statement_pdf_ciphertext(f) and not is_plaintext_statement_pdf(f)
                for f in files
            )
        if summary.stages[0].counts["failed"] and not offline:
            gmail.download_attachment.assert_not_called()
            assert row.id == aid and row.error_reason == "previous"
        return summary, row, files, gmail

    return run


async def test_retry_success_processes_only_selected_attachment_and_leaves_ciphertext(
    retry, db_session
):
    _, row, files, gmail = await retry(parts=("2", "1"), with_active_siblings=True)
    gmail.download_attachment.assert_called_once_with(
        gmail.build_gmail_service.return_value, "A", "fresh"
    )
    assert files and row.status == "parsed" and row.gmail_part_id == "1"
    assert (await db_session.scalars(select(Bill))).one().bank_code == "CTBC"


async def test_retry_parse_failure_leaves_only_ciphertext(retry):
    _, row, files, _ = await retry(accept=False)
    assert row.status == "parse_failed" and files


async def test_retry_decrypt_failure_leaves_bank_original_untouched(retry):
    summary, row, files, _ = await retry(locked=True)
    assert row.status == "decrypt_failed" and not any(summary.stages[2].counts.values())
    with pytest.raises(pikepdf.PasswordError):
        pikepdf.open(BytesIO(files[0]))


async def test_retry_download_failure_writes_no_new_file(retry):
    summary, row, _, _ = await retry(offline=True)
    assert summary.stages[0].counts["failed"] == 1 and row.status == "failed"


async def test_retry_missing_fubon_credentials_is_skipped_not_failed(retry):
    summary, row, _, _ = await retry(web=True)
    stage = summary.stages[0]
    assert (
        stage.counts["failed"] == 0
        and stage.counts["skipped"] == 1
        and not stage.errors
    )
    assert row.status == "fetch_credentials_missing"
    assert RunLifecycle.classify(summary).status == "succeeded"


async def _assert_failure(retry, reason, **kwargs):
    summary, _, _, _ = await retry(**kwargs)
    assert summary.stages[0].counts["failed"] == 1
    assert reason in summary.stages[0].errors[0]


async def test_retry_fails_when_part_is_not_in_source_message(retry):
    await _assert_failure(retry, "來源信件中找不到這份附件", parts=("2",))


async def test_retry_legacy_row_without_part_id_matches_single_filename(retry):
    _, row, files, _ = await retry(legacy=True)
    assert row.gmail_part_id == "1" and row.status == "parsed" and files


async def test_retry_legacy_row_fails_when_filename_matches_two_parts(retry):
    await _assert_failure(retry, "無法判定", legacy=True, parts=("1", "2"))


async def test_retry_fails_when_attachment_is_ignored(retry):
    await _assert_failure(retry, "已忽略", ignored=True)


async def test_retry_fails_when_attachment_id_is_unknown(retry):
    await _assert_failure(retry, "找不到帳單附件", unknown=True)


async def test_retry_web_fetch_fails_when_message_has_no_link(retry):
    await _assert_failure(retry, "來源信件沒有可下載的帳單連結", web=True, html=None)
