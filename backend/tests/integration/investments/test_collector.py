"""Integration tests for broker statement collector with fake Gmail API."""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any

import httplib2
import pikepdf
import pytest
import yaml
from fpdf import FPDF
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from rq.timeouts import JobTimeoutException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.errors import DecryptError
from ccas.investments.collector import (
    StatementNotFoundError,
    UnknownBrokerSourceError,
    collect_broker_statements,
)
from ccas.investments.config import load_brokers_config
from ccas.investments.run_lock import hold_broker_lock
from ccas.investments.runs import execute_investment_run
from ccas.storage import bank_credentials as bc
from ccas.storage.investments import read_statement_text
from ccas.storage.models import (
    BankConfig,
    Base,
    Bill,
    InvestmentErrorCode,
    InvestmentRun,
    InvestmentStatement,
    InvestmentStatementStatus,
    PipelineRun,
    PipelineRunStatus,
    StagedAttachment,
    Transaction,
)
from tests.conftest import build_test_settings

ROOT = Path(__file__).resolve().parents[4]

# Synthetic-only placeholders (never real addresses, names, IDs, or statements)
SYNTH_SUBJECT_PREFIX = "PRIVATE_SUBJECT_MARKER"
SYNTH_FILENAME_PREFIX = "PRIVATE_FILENAME_MARKER"
SYNTH_TEXT_PREFIX = "PRIVATE_TEXT_MARKER"
SYNTH_FILTER_MARKER = "PRIVATE_FILTER_SENDER"


def _build_pdf_bytes(text: str = "Synthetic statement line", pages: int = 1) -> bytes:
    pdf = FPDF()
    for _ in range(pages):
        pdf.add_page()
        pdf.set_font("Helvetica", size=12)
        if text:
            pdf.cell(0, 10, text=text)
    return bytes(pdf.output())


def _encrypt_pdf(raw: bytes, password: str) -> bytes:
    out = BytesIO()
    with pikepdf.open(BytesIO(raw)) as doc:
        doc.save(
            out,
            encryption=pikepdf.Encryption(user=password, owner=password, R=6),
        )
    return out.getvalue()


def _make_encrypted_pdf(text: str, password: str, *, pages: int = 1) -> bytes:
    return _encrypt_pdf(_build_pdf_bytes(text, pages=pages), password)


def _http_error(status: int, uri: str, content: bytes = b"{}") -> HttpError:
    resp = httplib2.Response({"status": str(status), "reason": "error"})
    return HttpError(resp, content, uri=uri)


@dataclass
class _FakeAttachment:
    part_id: str
    filename: str
    data: bytes
    size_override: int | None = None
    mime_type: str = "application/octet-stream"


@dataclass
class _FakeMessage:
    message_id: str
    subject: str
    date_header: str = "Wed, 10 Dec 2026 08:00:00 +0000"
    attachments: list[_FakeAttachment] = field(default_factory=list)
    html_body: str | None = None


class _FakeRequest:
    def __init__(self, fn: Callable[[], dict[str, Any]]) -> None:
        self._fn = fn

    def execute(self) -> dict[str, Any]:
        return self._fn()


class _FakeGmailService:
    """API-level fake so real ccas.ingestor.gmail_client runs end-to-end."""

    def __init__(
        self,
        *,
        search_pages: dict[str, list[list[str]]] | None = None,
        messages: dict[str, _FakeMessage] | None = None,
        search_errors: dict[str, Exception] | None = None,
        page_errors: dict[tuple[str, int], Exception] | None = None,
        get_errors: dict[str, Exception] | None = None,
        download_errors: dict[str, Exception] | None = None,
        attachment_id_counter: int = 0,
    ) -> None:
        self.search_pages = search_pages or {}
        self._messages = messages or {}
        self.search_errors = search_errors or {}
        self.page_errors = page_errors or {}
        self.get_errors = get_errors or {}
        self.download_errors = download_errors or {}
        self._counter = attachment_id_counter
        self._attachment_map: dict[tuple[str, str], bytes] = {}
        self.queries_sent: list[str] = []
        self.get_calls: list[str] = []
        self.download_calls: list[str] = []

    def _match_key(self, query: str) -> str | None:
        for key in self.search_pages:
            if key in query:
                return key
        for key in self.search_errors:
            if key in query:
                return key
        return None

    def users(self) -> _FakeGmailService:
        return self

    def messages(self) -> _FakeMessagesApi:
        return _FakeMessagesApi(self)


class _FakeMessagesApi:
    def __init__(self, root: _FakeGmailService) -> None:
        self._root = root

    def list(
        self,
        *,
        userId: str,  # noqa: N803
        q: str,
        pageToken: str | None = None,  # noqa: N803
    ) -> _FakeRequest:
        assert userId == "me"

        def _exec() -> dict[str, Any]:
            if pageToken is None:
                self._root.queries_sent.append(q)
            key = self._root._match_key(q)
            if key is None:
                return {"messages": []}
            if key in self._root.search_errors:
                raise self._root.search_errors[key]
            page_idx = int(pageToken) if pageToken is not None else 0
            if (key, page_idx) in self._root.page_errors:
                raise self._root.page_errors[(key, page_idx)]
            pages = self._root.search_pages.get(key, [])
            if page_idx >= len(pages):
                return {"messages": []}
            resp: dict[str, Any] = {
                "messages": [{"id": mid} for mid in pages[page_idx]]
            }
            if page_idx + 1 < len(pages):
                resp["nextPageToken"] = str(page_idx + 1)
            return resp

        return _FakeRequest(_exec)

    def get(self, *, userId: str, id: str) -> _FakeRequest:  # noqa: N803
        assert userId == "me"

        def _exec() -> dict[str, Any]:
            self._root.get_calls.append(id)
            if id in self._root.get_errors:
                raise self._root.get_errors[id]
            msg = self._root._messages[id]
            parts: list[dict[str, Any]] = []
            for att in msg.attachments:
                self._root._counter += 1
                att_id = f"ephemeral-{self._root._counter}"
                self._root._attachment_map[(id, att_id)] = att.data
                parts.append(
                    {
                        "partId": att.part_id,
                        "filename": att.filename,
                        "mimeType": att.mime_type,
                        "body": {
                            "attachmentId": att_id,
                            "size": (
                                att.size_override
                                if att.size_override is not None
                                else len(att.data)
                            ),
                        },
                    }
                )
            if not parts and msg.html_body is not None:
                encoded = base64.urlsafe_b64encode(
                    msg.html_body.encode("utf-8")
                ).decode("ascii")
                parts.append(
                    {
                        "partId": "0",
                        "mimeType": "text/html",
                        "body": {"data": encoded},
                    }
                )
            return {
                "id": msg.message_id,
                "payload": {
                    "headers": [
                        {"name": "Date", "value": msg.date_header},
                        {"name": "Subject", "value": msg.subject},
                    ],
                    "parts": parts,
                },
            }

        return _FakeRequest(_exec)

    def attachments(self) -> _FakeAttachmentsApi:
        return _FakeAttachmentsApi(self._root)


class _FakeAttachmentsApi:
    def __init__(self, root: _FakeGmailService) -> None:
        self._root = root

    def get(
        self,
        *,
        userId: str,  # noqa: N803
        messageId: str,  # noqa: N803
        id: str,
    ) -> _FakeRequest:
        assert userId == "me"

        def _exec() -> dict[str, Any]:
            self._root.download_calls.append(messageId)
            if messageId in self._root.download_errors:
                raise self._root.download_errors[messageId]
            data = self._root._attachment_map[(messageId, id)]
            return {"data": base64.urlsafe_b64encode(data).decode("ascii")}

        return _FakeRequest(_exec)


def _example_sources_config(
    *, enabled_codes: set[str] | None = None, lookback_days: int = 120
) -> dict[str, Any]:
    raw = yaml.safe_load((ROOT / "config/brokers.example.yaml").read_text("utf-8"))
    raw["enabled"] = True
    raw["lookback_days"] = lookback_days
    for src in raw["sources"]:
        code = src["source_code"]
        src["enabled"] = enabled_codes is None or code in enabled_codes
        src["gmail_filter"] = (
            f"from:{SYNTH_FILTER_MARKER}-{code.lower()}@example.invalid "
            f"subject:SYNTH_{code}"
        )
    return raw


def _write_config(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "brokers.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


async def _init_db(
    db_path: Path,
) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


@pytest.mark.real_isolation
@pytest.mark.asyncio
async def test_real_child_process_exports_text_and_times_out(tmp_path: Path) -> None:
    """The broker path works without the in-thread test double (#328)."""
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    engine, factory = await _init_db(tmp_path / "isolated.db")
    pw = "isolated-pw-123"
    messages = {
        mid: _FakeMessage(
            mid,
            "s",
            attachments=[_FakeAttachment("1", "s.pdf", _make_encrypted_pdf(mid, pw))],
        )
        for mid in ("m-export", "m-timeout")
    }
    try:
        # A child cannot even start in 1 ms, so the second run always times out.
        for mid, timeout in (("m-export", 60.0), ("m-timeout", 0.001)):
            settings = build_test_settings(
                brokers_config_path=cfg_path,
                master_key_path=tmp_path / "master.key",
                pdf_parse_timeout_seconds=timeout,
            )
            async with factory() as session:
                await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
                session.add(
                    InvestmentStatement(
                        source_code="YUANTA_SEC_MONTHLY",
                        broker_code="YUANTA_SEC",
                        document_type="monthly_statement",
                        gmail_message_id=mid,
                        gmail_part_id="1",
                        status=InvestmentStatementStatus.PENDING,
                    )
                )
                await session.commit()
            await execute_investment_run(
                factory, settings, gmail_service=_FakeGmailService(messages=messages)
            )

        async with factory() as session:
            rows = {
                r.gmail_message_id: r
                for r in (await session.scalars(select(InvestmentStatement))).all()
            }
            exported, timed_out = rows["m-export"], rows["m-timeout"]
            assert exported.status == InvestmentStatementStatus.EXPORTED
            assert exported.page_count == 1
            text = read_statement_text(exported, settings.master_key_manager)
            assert text is not None
            assert "m-export" in text
            assert timed_out.status == InvestmentStatementStatus.FAILED
            assert timed_out.error_code == InvestmentErrorCode.TEXT_TIMEOUT
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_all_example_sources_export_and_app_only_and_credit_tables_empty(
    tmp_path: Path,
) -> None:
    cfg_path = _write_config(tmp_path, _example_sources_config())
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "all.db")
    passwords = {
        "YUANTA_SEC": "pw-yuanta-001",
        "SINOPAC_SEC": "pw-sinopac-002",
        "FUBON_SEC": "pw-fubon-003",
        "CATHAY_SEC": "pw-cathay-004",
    }
    pdf_sources = [
        ("YUANTA_SEC_MONTHLY", "YUANTA_SEC"),
        ("SINOPAC_SEC_MONTHLY", "SINOPAC_SEC"),
        ("SINOPAC_SEC_SUB_MONTHLY", "SINOPAC_SEC"),
        ("FUBON_SEC_SUB_MONTHLY", "FUBON_SEC"),
        ("FUBON_SEC_SUB_DAILY", "FUBON_SEC"),
        ("CATHAY_SEC_DAILY", "CATHAY_SEC"),
    ]
    search_pages: dict[str, list[list[str]]] = {}
    messages: dict[str, _FakeMessage] = {}
    for code, ref in pdf_sources:
        mid = f"msg-{code}"
        search_pages[f"SYNTH_{code}"] = [[mid]]
        pdf_bytes = _make_encrypted_pdf(f"{SYNTH_TEXT_PREFIX}_{code}", passwords[ref])
        messages[mid] = _FakeMessage(
            message_id=mid,
            subject=f"{SYNTH_SUBJECT_PREFIX}_{code}",
            attachments=[
                _FakeAttachment(
                    part_id="1",
                    filename=f"{SYNTH_FILENAME_PREFIX}_{code}.pdf",
                    data=pdf_bytes,
                )
            ],
        )
    # Cathay monthly notice: no PDF attachment -> app_only
    search_pages["SYNTH_CATHAY_SEC_MONTHLY"] = [["msg-CATHAY_SEC_MONTHLY"]]
    messages["msg-CATHAY_SEC_MONTHLY"] = _FakeMessage(
        message_id="msg-CATHAY_SEC_MONTHLY",
        subject=f"{SYNTH_SUBJECT_PREFIX}_CATHAY_NOTICE",
        html_body="<p>PRIVATE_NOTICE_BODY_DO_NOT_STORE</p>",
    )
    fake_gmail = _FakeGmailService(search_pages=search_pages, messages=messages)

    try:
        async with factory() as session:
            for ref, pw in passwords.items():
                await bc.store_pdf_password(session, settings, ref, pw)
        run = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert len(run.source_summary) == 7

        async with factory() as session:
            rows = (
                await session.scalars(
                    select(InvestmentStatement).order_by(InvestmentStatement.id)
                )
            ).all()
            assert len(rows) == 7
            by_source = {r.source_code: r for r in rows}
            for code, _ref in pdf_sources:
                row = by_source[code]
                assert row.status == InvestmentStatementStatus.EXPORTED
                assert row.encrypted_text is not None
                assert f"{SYNTH_TEXT_PREFIX}_{code}" not in row.encrypted_text
                plaintext = read_statement_text(row, settings.master_key_manager)
                assert plaintext is not None
                assert f"{SYNTH_TEXT_PREFIX}_{code}" in plaintext
                assert row.page_count == 1
                assert row.text_chars == len(plaintext)
                assert row.error_code is None
                assert row.error_reason is None
                assert row.attempt_count == 1
                assert row.last_attempt_at is not None

            notice = by_source["CATHAY_SEC_MONTHLY"]
            assert notice.status == InvestmentStatementStatus.APP_ONLY
            assert notice.encrypted_text is None
            assert notice.text_chars is None
            assert notice.gmail_part_id == "body"

            # Credit card tables remain untouched
            assert (await session.scalars(select(Bill))).all() == []
            assert (await session.scalars(select(Transaction))).all() == []
            assert (await session.scalars(select(StagedAttachment))).all() == []
            assert (await session.scalars(select(PipelineRun))).all() == []

        # Rerun produces no duplicates and no re-downloads
        fake_gmail.download_calls.clear()
        fake_gmail.get_calls.clear()
        run2 = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run2.status == PipelineRunStatus.SUCCEEDED
        assert fake_gmail.download_calls == []
        async with factory() as session:
            assert len((await session.scalars(select(InvestmentStatement))).all()) == 7
        for entry in run2.source_summary:
            assert entry["new"] == 0
            assert entry["skipped"] == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_only_enabled_source_query_is_sent(tmp_path: Path) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "single.db")
    fake_gmail = _FakeGmailService()
    try:
        run = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert len(fake_gmail.queries_sent) == 1
        assert "SYNTH_YUANTA_SEC_MONTHLY" in fake_gmail.queries_sent[0]
        assert "after:" in fake_gmail.queries_sent[0]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lookback_zero_and_year_month_override(tmp_path: Path) -> None:
    data = _example_sources_config(
        enabled_codes={"YUANTA_SEC_MONTHLY"}, lookback_days=120
    )
    for src in data["sources"]:
        if src["source_code"] == "YUANTA_SEC_MONTHLY":
            src["lookback_days"] = 0
    cfg_path = _write_config(tmp_path, data)
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "lookback.db")
    fake_gmail = _FakeGmailService()
    try:
        await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert len(fake_gmail.queries_sent) == 1
        assert "after:" not in fake_gmail.queries_sent[0]
        assert "before:" not in fake_gmail.queries_sent[0]

        fake_gmail.queries_sent.clear()
        await execute_investment_run(
            factory,
            settings,
            year=2026,
            month=5,
            gmail_service=fake_gmail,
        )
        assert "after:2026/04/30 before:2026/06/01" in fake_gmail.queries_sent[0]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_other_ref_password_never_tried(tmp_path: Path) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"FUBON_SEC_SUB_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "ref_isolation.db")
    bank_pw = "credit-card-pw-999"
    wrong_sec_pw = "wrong-sec-pw-111"
    pdf_bytes = _make_encrypted_pdf("fubon statement", bank_pw)
    fake_gmail = _FakeGmailService(
        search_pages={"SYNTH_FUBON_SEC_SUB_MONTHLY": [["m-fubon"]]},
        messages={
            "m-fubon": _FakeMessage(
                message_id="m-fubon",
                subject="sub",
                attachments=[_FakeAttachment("1", "s.pdf", pdf_bytes)],
            )
        },
    )
    try:
        async with factory() as session:
            # FUBON credit card password happens to match PDF, but must NOT be tried
            await bc.store_pdf_password(session, settings, "FUBON", bank_pw)
            await bc.store_pdf_password(session, settings, "FUBON_SEC", wrong_sec_pw)
        run = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run.status == PipelineRunStatus.SUCCEEDED
        async with factory() as session:
            row = (await session.scalars(select(InvestmentStatement))).one()
            assert row.status == InvestmentStatementStatus.DECRYPT_FAILED
            assert row.error_code == InvestmentErrorCode.PASSWORD_REJECTED
            assert row.candidate_count == 1
            assert row.attempt_count == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_missing_password_skips_download_and_retries_outside_lookback(
    tmp_path: Path,
) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "missing_pw.db")
    pw = "yuanta-pw-added-later"
    pdf_bytes = _make_encrypted_pdf("old message content", pw)
    fake_gmail = _FakeGmailService(
        search_pages={"SYNTH_YUANTA_SEC_MONTHLY": [["m-old"]]},
        messages={
            "m-old": _FakeMessage(
                message_id="m-old",
                subject="old",
                attachments=[_FakeAttachment("1", "old.pdf", pdf_bytes)],
            )
        },
    )
    try:
        run1 = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run1.status == PipelineRunStatus.SUCCEEDED
        # Only search fetched m-old once; process must NOT call get_message or download
        assert fake_gmail.download_calls == []
        assert fake_gmail.get_calls == ["m-old"]
        async with factory() as session:
            row = (await session.scalars(select(InvestmentStatement))).one()
            assert row.status == InvestmentStatementStatus.PASSWORD_MISSING
            assert row.error_code == InvestmentErrorCode.PASSWORD_MISSING
            assert row.candidate_count == 0
            assert row.attempt_count == 0
            assert row.last_attempt_at is None
            # Make message older than lookback
            row.message_date = datetime.now(UTC) - timedelta(days=500)
            await session.commit()

        # Now add password and drop message from search results (outside lookback)
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
        fake_gmail.search_pages.clear()
        fake_gmail.get_calls.clear()

        run2 = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run2.status == PipelineRunStatus.SUCCEEDED
        assert fake_gmail.download_calls == ["m-old"]
        async with factory() as session:
            row = (await session.scalars(select(InvestmentStatement))).one()
            assert row.status == InvestmentStatementStatus.EXPORTED
            assert row.error_code is None
            assert row.error_reason is None
            assert row.attempt_count == 1
            assert row.candidate_count == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_search_failure_partial_search_and_ref_conflict_isolation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg_path = _write_config(
        tmp_path,
        _example_sources_config(
            enabled_codes={
                "YUANTA_SEC_MONTHLY",
                "SINOPAC_SEC_MONTHLY",
                "FUBON_SEC_SUB_MONTHLY",
                "CATHAY_SEC_DAILY",
            }
        ),
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "isolation.db")
    pw = "super-secret-pw-42"
    pdf_bytes = _make_encrypted_pdf(f"{SYNTH_TEXT_PREFIX}_OK", pw)
    secret_filter_uri = f"https://gmail.googleapis.com/gmail/v1/users/me/messages?q={SYNTH_FILTER_MARKER}"
    fake_gmail = _FakeGmailService(
        search_pages={
            "SYNTH_SINOPAC_SEC_MONTHLY": [["m-p1"], ["m-p2"]],
            "SYNTH_CATHAY_SEC_DAILY": [["m-ok"]],
        },
        search_errors={
            "SYNTH_YUANTA_SEC_MONTHLY": _http_error(500, secret_filter_uri),
        },
        page_errors={
            ("SYNTH_SINOPAC_SEC_MONTHLY", 1): _http_error(403, secret_filter_uri),
        },
        messages={
            "m-p1": _FakeMessage("m-p1", f"{SYNTH_SUBJECT_PREFIX}_P1", attachments=[]),
            "m-ok": _FakeMessage(
                "m-ok",
                f"{SYNTH_SUBJECT_PREFIX}_OK",
                attachments=[
                    _FakeAttachment("1", f"{SYNTH_FILENAME_PREFIX}.pdf", pdf_bytes)
                ],
            ),
        },
    )
    try:
        async with factory() as session:
            # Inactive bank config still reserves FUBON_SEC
            session.add(
                BankConfig(
                    bank_code="FUBON_SEC",
                    bank_name="Conflict Bank",
                    gmail_filter="from:bank@example.invalid",
                    is_active=False,
                )
            )
            await session.commit()
            await bc.store_pdf_password(session, settings, "CATHAY_SEC", pw)
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            await bc.store_pdf_password(session, settings, "SINOPAC_SEC", pw)

        with caplog.at_level(logging.DEBUG):
            run = await execute_investment_run(
                factory, settings, gmail_service=fake_gmail
            )

        assert run.status == PipelineRunStatus.FAILED
        by_src = {e["source_code"]: e for e in run.source_summary}
        assert by_src["YUANTA_SEC_MONTHLY"]["error"] is not None
        assert "GmailApiError" in by_src["YUANTA_SEC_MONTHLY"]["error"]
        assert "500" in by_src["YUANTA_SEC_MONTHLY"]["error"]
        assert by_src["SINOPAC_SEC_MONTHLY"]["error"] is not None
        assert "1" in by_src["SINOPAC_SEC_MONTHLY"]["error"]
        assert by_src["FUBON_SEC_SUB_MONTHLY"]["error"] is not None
        assert by_src["CATHAY_SEC_DAILY"]["error"] is None
        assert by_src["CATHAY_SEC_DAILY"]["status_counts"] == {"exported": 1}

        # Privacy check: no filter, password, subject, filename, text in
        # ccas logs (DEBUG+), non-ccas logs (INFO+), summary, or run error.
        filtered_logs = "\n".join(
            rec.getMessage() + (f"\n{rec.exc_text}" if rec.exc_text else "")
            for rec in caplog.records
            if rec.levelno >= logging.INFO or rec.name.startswith("ccas")
        )
        assert all(
            rec.exc_info is None
            for rec in caplog.records
            if rec.name.startswith("ccas")
        )
        dump = f"{filtered_logs}\n{run.source_summary}\n{run.error_message}"
        for forbidden in (
            SYNTH_FILTER_MARKER,
            pw,
            SYNTH_SUBJECT_PREFIX,
            SYNTH_FILENAME_PREFIX,
            SYNTH_TEXT_PREFIX,
        ):
            assert forbidden not in dump
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_duplicate_across_sources_and_empty_part_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg_path = _write_config(
        tmp_path,
        _example_sources_config(
            enabled_codes={"SINOPAC_SEC_MONTHLY", "SINOPAC_SEC_SUB_MONTHLY"}
        ),
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "dedupe.db")
    pw = "dup-pw-123"
    pdf_bytes = _make_encrypted_pdf("shared pdf", pw)
    fake_gmail = _FakeGmailService(
        search_pages={
            "SYNTH_SINOPAC_SEC_MONTHLY": [["m-shared"]],
            "SYNTH_SINOPAC_SEC_SUB_MONTHLY": [["m-shared"]],
        },
        messages={
            "m-shared": _FakeMessage(
                "m-shared",
                f"{SYNTH_SUBJECT_PREFIX}_SHARED",
                attachments=[
                    _FakeAttachment(
                        part_id="",
                        filename=f"{SYNTH_FILENAME_PREFIX}_shared.pdf",
                        data=pdf_bytes,
                    )
                ],
            )
        },
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "SINOPAC_SEC", pw)
        with caplog.at_level(logging.WARNING):
            run = await execute_investment_run(
                factory, settings, gmail_service=fake_gmail
            )
        assert run.status == PipelineRunStatus.SUCCEEDED
        async with factory() as session:
            rows = (await session.scalars(select(InvestmentStatement))).all()
            assert len(rows) == 1
            assert rows[0].source_code == "SINOPAC_SEC_MONTHLY"
            assert rows[0].gmail_part_id == f"file:{SYNTH_FILENAME_PREFIX}_shared.pdf"
            assert rows[0].status == InvestmentStatementStatus.EXPORTED

        by_src = {e["source_code"]: e for e in run.source_summary}
        assert by_src["SINOPAC_SEC_MONTHLY"]["new"] == 1
        assert by_src["SINOPAC_SEC_SUB_MONTHLY"]["skipped"] == 1
        # Cross-source duplicate warning carries counts only
        assert SYNTH_SUBJECT_PREFIX not in caplog.text
        assert SYNTH_FILENAME_PREFIX not in caplog.text
        assert "m-shared" not in caplog.text
        assert any(
            rec.levelno == logging.WARNING and "1" in rec.getMessage()
            for rec in caplog.records
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_secret_store_error_affects_only_that_ref(tmp_path: Path) -> None:
    cfg_path = _write_config(
        tmp_path,
        _example_sources_config(
            enabled_codes={"YUANTA_SEC_MONTHLY", "CATHAY_SEC_DAILY"}
        ),
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "secret_err.db")
    pw = "good-pw-789"
    fake_gmail = _FakeGmailService(
        search_pages={
            "SYNTH_YUANTA_SEC_MONTHLY": [["m-bad-ref"]],
            "SYNTH_CATHAY_SEC_DAILY": [["m-good-ref"]],
        },
        messages={
            "m-bad-ref": _FakeMessage(
                "m-bad-ref",
                "bad",
                attachments=[
                    _FakeAttachment("1", "b.pdf", _make_encrypted_pdf("bad", pw))
                ],
            ),
            "m-good-ref": _FakeMessage(
                "m-good-ref",
                "good",
                attachments=[
                    _FakeAttachment("1", "g.pdf", _make_encrypted_pdf("good", pw))
                ],
            ),
        },
    )

    async def _fake_resolve(_session: Any, _settings: Any, ref: str) -> tuple[str, ...]:
        if ref == "YUANTA_SEC":
            raise DecryptError("secret store unreadable secret-leak")
        return (pw,)

    try:
        from unittest.mock import patch

        with patch(
            "ccas.investments.collector.resolve_pdf_passwords",
            side_effect=_fake_resolve,
        ):
            run = await execute_investment_run(
                factory, settings, gmail_service=fake_gmail
            )

        assert run.status == PipelineRunStatus.SUCCEEDED
        assert fake_gmail.download_calls == ["m-good-ref"]
        async with factory() as session:
            rows = {
                r.source_code: r
                for r in (await session.scalars(select(InvestmentStatement))).all()
            }
            assert rows["YUANTA_SEC_MONTHLY"].status == InvestmentStatementStatus.FAILED
            assert (
                rows["YUANTA_SEC_MONTHLY"].error_code
                == InvestmentErrorCode.SECRET_STORE_ERROR
            )
            assert rows["YUANTA_SEC_MONTHLY"].attempt_count == 0
            assert "secret-leak" not in (rows["YUANTA_SEC_MONTHLY"].error_reason or "")
            assert rows["CATHAY_SEC_DAILY"].status == InvestmentStatementStatus.EXPORTED
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_all_item_error_codes_and_no_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
        pdf_parse_timeout_seconds=0.2,
    )
    engine, factory = await _init_db(tmp_path / "errors.db")
    pw = "err-pw-123"
    big_limit = 30 * 1024 * 1024
    messages = {
        "m-part-missing": _FakeMessage(
            "m-part-missing",
            "pm",
            attachments=[_FakeAttachment("99", "moved.pdf", b"x")],
        ),
        "m-too-large-meta": _FakeMessage(
            "m-too-large-meta",
            "tl",
            attachments=[
                _FakeAttachment("1", "big.pdf", b"x", size_override=big_limit + 1)
            ],
        ),
        "m-dl-fail": _FakeMessage(
            "m-dl-fail",
            "dl",
            attachments=[_FakeAttachment("1", "dl.pdf", b"x")],
        ),
        "m-bad-pdf": _FakeMessage(
            "m-bad-pdf",
            "bp",
            attachments=[_FakeAttachment("1", "bad.pdf", b"not-a-pdf")],
        ),
        "m-blank": _FakeMessage(
            "m-blank",
            "bl",
            attachments=[
                _FakeAttachment("1", "blank.pdf", _make_encrypted_pdf("   ", pw))
            ],
        ),
    }
    fake_gmail = _FakeGmailService(
        messages=messages,
        download_errors={
            "m-dl-fail": _http_error(
                502, f"https://gmail.googleapis.com?q={SYNTH_FILTER_MARKER}"
            )
        },
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            for mid in messages:
                session.add(
                    InvestmentStatement(
                        source_code="YUANTA_SEC_MONTHLY",
                        broker_code="YUANTA_SEC",
                        document_type="monthly_statement",
                        gmail_message_id=mid,
                        gmail_part_id="1",
                        status=InvestmentStatementStatus.PENDING,
                    )
                )
            await session.commit()

        await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        # Metadata size > 30MB must NOT call download
        assert "m-too-large-meta" not in fake_gmail.download_calls

        async with factory() as session:
            by_mid = {
                r.gmail_message_id: r
                for r in (await session.scalars(select(InvestmentStatement))).all()
            }
            assert (
                by_mid["m-part-missing"].error_code
                == InvestmentErrorCode.PART_NOT_FOUND
            )
            assert (
                by_mid["m-too-large-meta"].error_code
                == InvestmentErrorCode.ATTACHMENT_TOO_LARGE
            )
            assert by_mid["m-dl-fail"].error_code == InvestmentErrorCode.DOWNLOAD_FAILED
            assert SYNTH_FILTER_MARKER not in (by_mid["m-dl-fail"].error_reason or "")
            assert (
                by_mid["m-bad-pdf"].error_code
                == InvestmentErrorCode.TEXT_EXTRACTION_FAILED
            )
            assert by_mid["m-blank"].status == InvestmentStatementStatus.NO_TEXT
            assert by_mid["m-blank"].page_count == 1
            assert by_mid["m-blank"].text_chars == 0
            assert by_mid["m-blank"].encrypted_text is None
            assert by_mid["m-blank"].error_code is None

        # Test text_timeout
        import time

        timeout_msg = _FakeMessage(
            "m-timeout",
            "to",
            attachments=[
                _FakeAttachment("1", "to.pdf", _make_encrypted_pdf("timeout", pw))
            ],
        )
        fake_gmail._messages["m-timeout"] = timeout_msg
        async with factory() as session:
            session.add(
                InvestmentStatement(
                    source_code="YUANTA_SEC_MONTHLY",
                    broker_code="YUANTA_SEC",
                    document_type="monthly_statement",
                    gmail_message_id="m-timeout",
                    gmail_part_id="1",
                    status=InvestmentStatementStatus.PENDING,
                )
            )
            await session.commit()

        def _slow_extract(_data: bytes, _name: str) -> str:
            time.sleep(1.0)
            return "late"

        monkeypatch.setattr(
            "ccas.investments.collector.extract_pdf_text", _slow_extract
        )
        await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        async with factory() as session:
            row = (
                await session.scalars(
                    select(InvestmentStatement).where(
                        InvestmentStatement.gmail_message_id == "m-timeout"
                    )
                )
            ).one()
            assert row.status == InvestmentStatementStatus.FAILED
            assert row.error_code == InvestmentErrorCode.TEXT_TIMEOUT
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_actual_download_size_over_limit_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "actual_size.db")
    pw = "size-pw-123"
    # Advertise small metadata size, then return >30MB from download_attachment
    fake_gmail = _FakeGmailService(
        messages={
            "m-sneaky-big": _FakeMessage(
                "m-sneaky-big",
                "big",
                attachments=[
                    _FakeAttachment("1", "big.pdf", b"small", size_override=5)
                ],
            )
        }
    )
    monkeypatch.setattr("ccas.investments.collector._MAX_ATTACHMENT_BYTES", 10)
    fake_gmail._messages["m-sneaky-big"].attachments[0].data = b"x" * 20
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            session.add(
                InvestmentStatement(
                    source_code="YUANTA_SEC_MONTHLY",
                    broker_code="YUANTA_SEC",
                    document_type="monthly_statement",
                    gmail_message_id="m-sneaky-big",
                    gmail_part_id="1",
                    status=InvestmentStatementStatus.PENDING,
                )
            )
            await session.commit()
        await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        async with factory() as session:
            row = (await session.scalars(select(InvestmentStatement))).one()
            assert row.status == InvestmentStatementStatus.FAILED
            assert row.error_code == InvestmentErrorCode.ATTACHMENT_TOO_LARGE
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_force_rules_and_failed_force_preserves_exported_row(
    tmp_path: Path,
) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "force.db")
    pw = "force-pw-123"
    pdf_bytes = _make_encrypted_pdf("original exported text", pw)
    fake_gmail = _FakeGmailService(
        search_pages={"SYNTH_YUANTA_SEC_MONTHLY": [["m-exp", "m-app"]]},
        messages={
            "m-exp": _FakeMessage(
                "m-exp",
                "exp",
                attachments=[_FakeAttachment("1", "exp.pdf", pdf_bytes)],
            ),
            "m-app": _FakeMessage("m-app", "app", attachments=[]),
        },
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
        await execute_investment_run(factory, settings, gmail_service=fake_gmail)

        async with factory() as session:
            rows = {
                r.gmail_message_id: r
                for r in (await session.scalars(select(InvestmentStatement))).all()
            }
            exp_id = rows["m-exp"].id
            orig_cipher = rows["m-exp"].encrypted_text
            app_id = rows["m-app"].id

        # Unknown statement id -> StatementNotFoundError
        with pytest.raises(StatementNotFoundError):
            async with hold_broker_lock(factory, wait_seconds=0) as lease:
                async with factory() as session:
                    await collect_broker_statements(
                        session,
                        settings,
                        load_brokers_config(settings),
                        lease=lease,
                        statement_id=99999,
                        gmail_service=fake_gmail,
                    )

        # Disabled source -> UnknownBrokerSourceError (keep cfg_path enabled)
        disabled_cfg = tmp_path / "disabled_brokers.yaml"
        disabled_cfg.write_text(
            yaml.safe_dump(_example_sources_config(enabled_codes=set())),
            encoding="utf-8",
        )
        disabled_settings = build_test_settings(
            brokers_config_path=disabled_cfg,
            master_key_path=tmp_path / "master.key",
        )
        with pytest.raises(UnknownBrokerSourceError):
            async with hold_broker_lock(factory, wait_seconds=0) as lease:
                async with factory() as session:
                    await collect_broker_statements(
                        session,
                        disabled_settings,
                        load_brokers_config(disabled_settings),
                        lease=lease,
                        statement_id=exp_id,
                        gmail_service=fake_gmail,
                    )

        # Terminal row without force is left alone (no download)
        fake_gmail.download_calls.clear()
        await execute_investment_run(
            factory,
            settings,
            statement_id=exp_id,
            force=False,
            gmail_service=fake_gmail,
        )
        assert fake_gmail.download_calls == []

        # app_only is left alone even with force=True
        await execute_investment_run(
            factory, settings, statement_id=app_id, force=True, gmail_service=fake_gmail
        )
        assert fake_gmail.download_calls == []

        # Forced re-collection failure keeps exported status, text, and error fields
        fake_gmail.download_errors["m-exp"] = _http_error(
            503, "https://example.invalid"
        )
        run = await execute_investment_run(
            factory, settings, statement_id=exp_id, force=True, gmail_service=fake_gmail
        )
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert run.source_summary[0]["status_counts"] == {"failed": 1}
        async with factory() as session:
            refreshed = await session.get(InvestmentStatement, exp_id)
            assert refreshed is not None
            assert refreshed.status == InvestmentStatementStatus.EXPORTED
            assert refreshed.encrypted_text == orig_cipher
            assert refreshed.error_code is None
            assert refreshed.error_reason is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rq_timeout_inside_item_stops_later_items_and_fails_run(
    tmp_path: Path,
) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "item_timeout.db")
    pw = "to-pw-123"
    fake_gmail = _FakeGmailService(
        messages={
            "m-1": _FakeMessage(
                "m-1",
                "one",
                attachments=[
                    _FakeAttachment("1", "1.pdf", _make_encrypted_pdf("one", pw))
                ],
            ),
            "m-2": _FakeMessage(
                "m-2",
                "two",
                attachments=[
                    _FakeAttachment("1", "2.pdf", _make_encrypted_pdf("two", pw))
                ],
            ),
        },
        download_errors={"m-1": JobTimeoutException("worker timeout")},
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            for mid in ("m-1", "m-2"):
                session.add(
                    InvestmentStatement(
                        source_code="YUANTA_SEC_MONTHLY",
                        broker_code="YUANTA_SEC",
                        document_type="monthly_statement",
                        gmail_message_id=mid,
                        gmail_part_id="1",
                        status=InvestmentStatementStatus.PENDING,
                    )
                )
            await session.commit()

        with pytest.raises(JobTimeoutException):
            await execute_investment_run(factory, settings, gmail_service=fake_gmail)

        # Second item must NOT have been fetched/processed
        assert "m-2" not in fake_gmail.get_calls
        async with factory() as session:
            run = (await session.scalars(select(InvestmentRun))).one()
            assert run.status == PipelineRunStatus.FAILED
            assert run.completed_at is not None
            second = (
                await session.scalars(
                    select(InvestmentStatement).where(
                        InvestmentStatement.gmail_message_id == "m-2"
                    )
                )
            ).one()
            assert second.status == InvestmentStatementStatus.PENDING
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_error_fails_whole_run_with_sanitized_message(
    tmp_path: Path,
) -> None:
    cfg_path = _write_config(
        tmp_path,
        _example_sources_config(
            enabled_codes={"YUANTA_SEC_MONTHLY", "CATHAY_SEC_DAILY"}
        ),
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "refresh_err.db")
    fake_gmail = _FakeGmailService(
        search_errors={
            "SYNTH_YUANTA_SEC_MONTHLY": RefreshError(
                f"invalid_grant {SYNTH_FILTER_MARKER}"
            )
        }
    )
    try:
        run = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run.status == PipelineRunStatus.FAILED
        assert run.error_message is not None
        assert "RefreshError" in run.error_message
        assert SYNTH_FILTER_MARKER not in run.error_message
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_forced_recollect_no_text_and_failure_preserve_exported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "force_no_text.db")
    pw1 = "force-pw-1"
    pw2 = "force-pw-2"
    orig_pdf = _make_encrypted_pdf("original exported text", pw1)
    blank_pdf = _make_encrypted_pdf("   ", pw1)
    fake_gmail = _FakeGmailService(
        search_pages={"SYNTH_YUANTA_SEC_MONTHLY": [["m-exp"]]},
        messages={
            "m-exp": _FakeMessage(
                "m-exp",
                "exp",
                attachments=[_FakeAttachment("1", "exp.pdf", orig_pdf)],
            )
        },
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw1)
        await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        async with factory() as session:
            row = (await session.scalars(select(InvestmentStatement))).one()
            stmt_id = row.id
            orig_cipher = row.encrypted_text
            orig_pages = row.page_count
            orig_chars = row.text_chars
            orig_attempt_at = row.last_attempt_at
            assert row.attempt_count == 1
            assert row.candidate_count == 1
            # Add a second candidate password so candidate_count changes to 2.
            await bc.add_pdf_password_candidate(
                session, settings, "YUANTA_SEC", pw2, label="alt"
            )

        # Forced re-collection yields no_text: preserve exported row, update counters
        fake_gmail._messages["m-exp"].attachments[0].data = blank_pdf
        with caplog.at_level(logging.WARNING, logger="ccas.investments.collector"):
            run = await execute_investment_run(
                factory,
                settings,
                statement_id=stmt_id,
                force=True,
                gmail_service=fake_gmail,
            )
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert run.source_summary[0]["status_counts"] == {"no_text": 1}
        assert any("no_text" in rec.getMessage() for rec in caplog.records)
        async with factory() as session:
            refreshed = await session.get(InvestmentStatement, stmt_id)
            assert refreshed is not None
            assert refreshed.status == InvestmentStatementStatus.EXPORTED
            assert refreshed.encrypted_text == orig_cipher
            assert refreshed.page_count == orig_pages
            assert refreshed.text_chars == orig_chars
            assert refreshed.error_code is None
            assert refreshed.error_reason is None
            assert refreshed.attempt_count == 2
            assert refreshed.candidate_count == 2
            assert refreshed.last_attempt_at is not None
            assert orig_attempt_at is not None
            assert refreshed.last_attempt_at >= orig_attempt_at

        # Forced re-collection fails on download: preserve row, still bump attempt_count
        fake_gmail.download_errors["m-exp"] = _http_error(
            503, "https://example.invalid"
        )
        run2 = await execute_investment_run(
            factory,
            settings,
            statement_id=stmt_id,
            force=True,
            gmail_service=fake_gmail,
        )
        assert run2.source_summary[0]["status_counts"] == {"failed": 1}
        async with factory() as session:
            refreshed = await session.get(InvestmentStatement, stmt_id)
            assert refreshed is not None
            assert refreshed.status == InvestmentStatementStatus.EXPORTED
            assert refreshed.encrypted_text == orig_cipher
            assert refreshed.page_count == orig_pages
            assert refreshed.text_chars == orig_chars
            assert refreshed.error_code is None
            assert refreshed.error_reason is None
            assert refreshed.attempt_count == 3
            assert refreshed.candidate_count == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_attempt_committed_before_parser_and_new_rows_run_before_retried_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "ordering.db")
    pw = "order-pw-123"
    fake_gmail = _FakeGmailService(
        messages={
            "m-old-retry": _FakeMessage(
                "m-old-retry",
                "old",
                attachments=[
                    _FakeAttachment("1", "old.pdf", _make_encrypted_pdf("old", pw))
                ],
            ),
            "m-new": _FakeMessage(
                "m-new",
                "new",
                attachments=[
                    _FakeAttachment("1", "new.pdf", _make_encrypted_pdf("new", pw))
                ],
            ),
        }
    )
    import ccas.investments.collector as collector_mod

    real_unlock = collector_mod.unlock_pdf_bytes
    seen_order: list[str] = []
    attempts_at_parse: dict[str, tuple[int, datetime | None]] = {}

    def _spy_unlock(data: bytes, passwords: Any) -> Any:
        # Check committed DB state synchronously via sqlite3 while parser runs.
        import sqlite3

        mid = fake_gmail.get_calls[-1]
        seen_order.append(mid)
        with sqlite3.connect(tmp_path / "ordering.db") as conn:
            row = conn.execute(
                "SELECT attempt_count, last_attempt_at FROM investment_statements "
                "WHERE gmail_message_id = ?",
                (mid,),
            ).fetchone()
            assert row is not None
            attempts_at_parse[mid] = (row[0], row[1])
        return real_unlock(data, passwords)

    monkeypatch.setattr(collector_mod, "unlock_pdf_bytes", _spy_unlock)

    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            # Lower id, higher attempt_count -> must run AFTER newer row
            session.add(
                InvestmentStatement(
                    source_code="YUANTA_SEC_MONTHLY",
                    broker_code="YUANTA_SEC",
                    document_type="monthly_statement",
                    gmail_message_id="m-old-retry",
                    gmail_part_id="1",
                    status=InvestmentStatementStatus.PENDING,
                    attempt_count=2,
                )
            )
            await session.flush()
            session.add(
                InvestmentStatement(
                    source_code="YUANTA_SEC_MONTHLY",
                    broker_code="YUANTA_SEC",
                    document_type="monthly_statement",
                    gmail_message_id="m-new",
                    gmail_part_id="1",
                    status=InvestmentStatementStatus.PENDING,
                    attempt_count=0,
                )
            )
            await session.commit()

        run = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert seen_order == ["m-new", "m-old-retry"]
        assert attempts_at_parse["m-new"][0] == 1
        assert attempts_at_parse["m-new"][1] is not None
        assert attempts_at_parse["m-old-retry"][0] == 3
        assert attempts_at_parse["m-old-retry"][1] is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_outcome_commit_error_isolates_row_and_keeps_retryable_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "commit_iso.db")
    pw = "iso-pw-123"
    fake_gmail = _FakeGmailService(
        messages={
            "m-1": _FakeMessage(
                "m-1",
                "one",
                attachments=[
                    _FakeAttachment("1", "1.pdf", _make_encrypted_pdf("one", pw))
                ],
            ),
            "m-2": _FakeMessage(
                "m-2",
                "two",
                attachments=[
                    _FakeAttachment("1", "2.pdf", _make_encrypted_pdf("two", pw))
                ],
            ),
        }
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            for mid in ("m-1", "m-2"):
                session.add(
                    InvestmentStatement(
                        source_code="YUANTA_SEC_MONTHLY",
                        broker_code="YUANTA_SEC",
                        document_type="monthly_statement",
                        gmail_message_id=mid,
                        gmail_part_id="1",
                        status=InvestmentStatementStatus.PENDING,
                    )
                )
            await session.commit()

        real_commit = AsyncSession.commit
        failed_m1_outcome = False

        async def _fail_first_outcome_commit(self: AsyncSession) -> None:
            nonlocal failed_m1_outcome
            for obj in self.dirty:
                if (
                    isinstance(obj, InvestmentStatement)
                    and obj.gmail_message_id == "m-1"
                    and obj.status == InvestmentStatementStatus.EXPORTED
                    and not failed_m1_outcome
                ):
                    failed_m1_outcome = True
                    raise OperationalError("UPDATE", {}, Exception("disk busy"))
            await real_commit(self)

        monkeypatch.setattr(AsyncSession, "commit", _fail_first_outcome_commit)

        run = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert run.source_summary[0]["status_counts"] == {"failed": 1, "exported": 1}

        async with factory() as session:
            rows = {
                r.gmail_message_id: r
                for r in (await session.scalars(select(InvestmentStatement))).all()
            }
            # Retryable state preserved; never mislabeled text_extraction_failed.
            assert rows["m-1"].status == InvestmentStatementStatus.PENDING
            assert rows["m-1"].error_code is None
            assert rows["m-2"].status == InvestmentStatementStatus.EXPORTED
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_insert_integrity_error_is_skipped_and_collection_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import IntegrityError

    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "race.db")
    pw = "race-pw-123"
    fake_gmail = _FakeGmailService(
        search_pages={"SYNTH_YUANTA_SEC_MONTHLY": [["m-race", "m-ok"]]},
        messages={
            "m-race": _FakeMessage(
                "m-race",
                "race",
                attachments=[
                    _FakeAttachment("1", "r.pdf", _make_encrypted_pdf("race", pw))
                ],
            ),
            "m-ok": _FakeMessage(
                "m-ok",
                "ok",
                attachments=[
                    _FakeAttachment("1", "o.pdf", _make_encrypted_pdf("ok", pw))
                ],
            ),
        },
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)

        real_commit = AsyncSession.commit
        raced = False

        async def _race_once(self: AsyncSession) -> None:
            nonlocal raced
            for obj in self.new:
                if (
                    isinstance(obj, InvestmentStatement)
                    and obj.gmail_message_id == "m-race"
                    and not raced
                ):
                    raced = True
                    raise IntegrityError("INSERT", {}, Exception("unique constraint"))
            await real_commit(self)

        monkeypatch.setattr(AsyncSession, "commit", _race_once)

        run = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run.status == PipelineRunStatus.SUCCEEDED
        assert run.source_summary[0]["skipped"] == 1
        assert run.source_summary[0]["new"] == 1
        assert run.source_summary[0]["error"] is None
        async with factory() as session:
            rows = (await session.scalars(select(InvestmentStatement))).all()
            assert [r.gmail_message_id for r in rows] == ["m-ok"]
            assert rows[0].status == InvestmentStatementStatus.EXPORTED
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_discovery_db_error_becomes_source_error_and_other_sources_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    cfg_path = _write_config(
        tmp_path,
        _example_sources_config(
            enabled_codes={"YUANTA_SEC_MONTHLY", "CATHAY_SEC_DAILY"}
        ),
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "disc_db_err.db")
    pw = "disc-pw-123"
    fake_gmail = _FakeGmailService(
        search_pages={
            "SYNTH_YUANTA_SEC_MONTHLY": [["m-fail-src"]],
            "SYNTH_CATHAY_SEC_DAILY": [["m-good-src"]],
        },
        messages={
            "m-fail-src": _FakeMessage(
                "m-fail-src",
                "fail",
                attachments=[
                    _FakeAttachment("1", "f.pdf", _make_encrypted_pdf("fail", pw))
                ],
            ),
            "m-good-src": _FakeMessage(
                "m-good-src",
                "good",
                attachments=[
                    _FakeAttachment("1", "g.pdf", _make_encrypted_pdf("good", pw))
                ],
            ),
        },
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            await bc.store_pdf_password(session, settings, "CATHAY_SEC", pw)

        real_commit = AsyncSession.commit

        async def _fail_yuanta_insert(self: AsyncSession) -> None:
            for obj in self.new:
                if (
                    isinstance(obj, InvestmentStatement)
                    and obj.source_code == "YUANTA_SEC_MONTHLY"
                ):
                    raise OperationalError("INSERT", {}, Exception("db error detail"))
            await real_commit(self)

        monkeypatch.setattr(AsyncSession, "commit", _fail_yuanta_insert)

        run = await execute_investment_run(factory, settings, gmail_service=fake_gmail)
        assert run.status == PipelineRunStatus.FAILED
        by_src = {e["source_code"]: e for e in run.source_summary}
        assert by_src["YUANTA_SEC_MONTHLY"]["error"] is not None
        assert "OperationalError" in by_src["YUANTA_SEC_MONTHLY"]["error"]
        assert "db error detail" not in by_src["YUANTA_SEC_MONTHLY"]["error"]
        assert by_src["CATHAY_SEC_DAILY"]["error"] is None
        assert by_src["CATHAY_SEC_DAILY"]["status_counts"] == {"exported": 1}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_gmail_auth_error_building_service_leaves_attempt_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ccas.ingestor.auth import GmailAuthError

    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "auth_build.db")
    pw = "auth-pw-123"
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            stmt = InvestmentStatement(
                source_code="YUANTA_SEC_MONTHLY",
                broker_code="YUANTA_SEC",
                document_type="monthly_statement",
                gmail_message_id="m-auth",
                gmail_part_id="1",
                status=InvestmentStatementStatus.PENDING,
            )
            session.add(stmt)
            await session.commit()
            stmt_id = stmt.id

        def _fail_auth(*_args: Any, **_kwargs: Any) -> Any:
            raise GmailAuthError("expired token")

        monkeypatch.setattr("ccas.investments.collector.load_credentials", _fail_auth)

        run = await execute_investment_run(factory, settings, statement_id=stmt_id)
        assert run.status == PipelineRunStatus.FAILED
        async with factory() as session:
            stored = await session.get(InvestmentStatement, stmt_id)
            assert stored is not None
            assert stored.attempt_count == 0
            assert stored.last_attempt_at is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_collector_timeout_on_second_item_keeps_first_item_summary(
    tmp_path: Path,
) -> None:
    cfg_path = _write_config(
        tmp_path, _example_sources_config(enabled_codes={"YUANTA_SEC_MONTHLY"})
    )
    settings = build_test_settings(
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "master.key",
    )
    engine, factory = await _init_db(tmp_path / "partial_real.db")
    pw = "partial-pw-123"
    fake_gmail = _FakeGmailService(
        messages={
            "m-first": _FakeMessage(
                "m-first",
                "first",
                attachments=[
                    _FakeAttachment("1", "1.pdf", _make_encrypted_pdf("first", pw))
                ],
            ),
            "m-second": _FakeMessage(
                "m-second",
                "second",
                attachments=[
                    _FakeAttachment("1", "2.pdf", _make_encrypted_pdf("second", pw))
                ],
            ),
        },
        download_errors={"m-second": JobTimeoutException("worker timeout")},
    )
    try:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", pw)
            for mid in ("m-first", "m-second"):
                session.add(
                    InvestmentStatement(
                        source_code="YUANTA_SEC_MONTHLY",
                        broker_code="YUANTA_SEC",
                        document_type="monthly_statement",
                        gmail_message_id=mid,
                        gmail_part_id="1",
                        status=InvestmentStatementStatus.PENDING,
                    )
                )
            await session.commit()

        with pytest.raises(JobTimeoutException):
            await execute_investment_run(factory, settings, gmail_service=fake_gmail)

        async with factory() as session:
            run = (await session.scalars(select(InvestmentRun))).one()
            assert run.status == PipelineRunStatus.FAILED
            assert run.source_summary[0]["status_counts"] == {"exported": 1}
    finally:
        await engine.dispose()
