"""Integration tests for investment service, CLI text command, and MCP gates (#320)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any

import jsonschema
import pikepdf
import pytest
import yaml
from click.testing import CliRunner
from fpdf import FPDF
from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.cli import cli
from ccas.config import Settings
from ccas.ingestor.gmail_client import GmailAttachmentMeta, GmailMessage
from ccas.services.query_errors import AgentQueryError, QueryErrorKind
from ccas.services.schemas import (
    GetInvestmentStatementTextInput,
    ListInvestmentStatementsInput,
    RetryInvestmentStatementInput,
)
from ccas.storage import bank_credentials as bc
from ccas.storage.investments import export_statement_text
from ccas.storage.models import (
    BankSecret,
    Base,
    Bill,
    InvestmentRun,
    InvestmentStatement,
    InvestmentStatementStatus,
    PipelineRunStatus,
    Transaction,
)
from tests.conftest import build_test_settings
from tests.hang_guard import HANG_GUARD_SECONDS

_READ_TOOLS = (
    "list_bills",
    "get_bill",
    "query_transactions",
    "get_payment_due",
    "budget_status",
    "pipeline_status",
)
_OPERATION_TOOLS = ("gmail_auth_status", "trigger_bank_pipeline")
_INV_READ_TOOLS = ("list_investment_statements", "get_investment_statement_text")
_INV_OP_TOOLS = ("retry_investment_statement",)
_METHOD_NOT_FOUND = -32601

_PW_SENTINEL = "SYNTH-BROKER-PW-77"
_NID_SENTINEL = "A123456789"
_MSG_ID_SENTINEL = "msg-synth-secret-id-001"
_FILTER_SENTINEL = "from:synth-sender@example.invalid subject:synth-monthly"


def _write_brokers_yaml(
    path: Path, *, enabled: bool = True, source_enabled: bool = True
) -> Path:
    path.write_text(
        yaml.safe_dump(
            {
                "enabled": enabled,
                "lookback_days": 120,
                "sources": [
                    {
                        "source_code": "YUANTA_SEC_MONTHLY",
                        "enabled": source_enabled,
                        "broker_code": "YUANTA_SEC",
                        "broker_name": "Synthetic Broker",
                        "document_type": "monthly_statement",
                        "content": "pdf",
                        "gmail_filter": _FILTER_SENTINEL,
                        "password_ref": "YUANTA_SEC",
                        "password_rule_hint": "Uppercase ID hint",
                        "parser": "text_export",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def _build_encrypted_pdf(text: str, password: str) -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(0, 10, text=text)
    raw = bytes(pdf.output())
    out = BytesIO()
    with pikepdf.open(BytesIO(raw)) as doc:
        doc.save(out, encryption=pikepdf.Encryption(user=password, owner=password, R=6))
    return out.getvalue()


@pytest.fixture
async def db_env(
    tmp_path: Path,
) -> AsyncIterator[tuple[Path, async_sessionmaker[AsyncSession], Settings]]:
    db_path = tmp_path / "inv_mcp.db"
    cfg_path = _write_brokers_yaml(tmp_path / "brokers.yaml")
    settings = build_test_settings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        brokers_config_path=cfg_path,
        master_key_path=tmp_path / "secrets" / "master.key",
    )
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield db_path, factory, settings
    await engine.dispose()


def _assert_no_leaks(text: str) -> None:
    for sentinel in (
        _PW_SENTINEL,
        _PW_SENTINEL.lower(),
        _NID_SENTINEL,
        _NID_SENTINEL.lower(),
        _MSG_ID_SENTINEL,
        _FILTER_SENTINEL,
        "synth-sender@example.invalid",
        "gAAAA",
    ):
        assert sentinel not in text


async def _call_server(
    method: str,
    params: Any,
    *,
    enable_operations: bool | None = None,
    enable_investments: bool | None = None,
) -> Any:
    from ccas.mcp.server import create_server

    server = create_server(
        enable_operations=enable_operations,
        enable_investments=enable_investments,
    )
    entry = server.get_request_handler(method)
    assert entry is not None
    return await entry.handler(None, params)  # pyright: ignore[reportArgumentType]


def test_settings_mcp_enable_investments_defaults_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("API_TOKEN", "test-token")
    monkeypatch.delenv("MCP_ENABLE_INVESTMENTS", raising=False)
    assert Settings(_env_file=None).mcp_enable_investments is False

    monkeypatch.setenv("MCP_ENABLE_INVESTMENTS", "true")
    assert Settings(_env_file=None).mcp_enable_investments is True


@pytest.mark.parametrize(
    ("ops", "inv", "expected"),
    [
        (False, False, _READ_TOOLS),
        (True, False, _READ_TOOLS + _OPERATION_TOOLS),
        (False, True, _READ_TOOLS + _INV_READ_TOOLS),
        (True, True, _READ_TOOLS + _OPERATION_TOOLS + _INV_READ_TOOLS + _INV_OP_TOOLS),
    ],
)
async def test_mcp_four_gate_combinations_list_and_direct_call(
    tmp_path: Path,
    db_env: tuple[Path, async_sessionmaker[AsyncSession], Settings],
    monkeypatch: pytest.MonkeyPatch,
    ops: bool,
    inv: bool,
    expected: tuple[str, ...],
) -> None:
    import ccas.mcp.server as mcp_server

    _db_path, factory, base = db_env
    settings = base.model_copy(
        update={"mcp_enable_operations": ops, "mcp_enable_investments": inv}
    )
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "get_session_factory", lambda: factory)

    listed = await _call_server("tools/list", None)
    names = tuple(t.name for t in listed.tools)
    assert names == expected

    tools_by_name = {t.name: t for t in listed.tools}
    for tool in listed.tools:
        jsonschema.Draft202012Validator.check_schema(tool.input_schema)
        jsonschema.Draft202012Validator.check_schema(tool.output_schema)

    if inv:
        for read_name in _INV_READ_TOOLS:
            ann = tools_by_name[read_name].annotations
            assert ann is not None and ann.read_only_hint is True
        desc = tools_by_name["get_investment_statement_text"].description or ""
        assert "data" in desc.lower() and "instruction" in desc.lower()
        assert "e-mail" in desc.lower() or "email" in desc.lower()
    if ops and inv:
        ann = tools_by_name["retry_investment_statement"].annotations
        assert ann is not None and ann.read_only_hint is False

    all_gated = (
        ("gmail_auth_status", {}),
        ("trigger_bank_pipeline", {"bank_code": "CTBC", "confirm": True}),
        ("list_investment_statements", {}),
        ("get_investment_statement_text", {"statement_id": 1}),
        ("retry_investment_statement", {"statement_id": 1, "confirm": True}),
    )
    for name, args in all_gated:
        if name in expected:
            continue
        with pytest.raises(MCPError) as exc_info:
            await _call_server(
                "tools/call",
                types.CallToolRequestParams(name=name, arguments=args),
            )
        assert exc_info.value.code == _METHOD_NOT_FOUND

    # No new resources or prompts.
    res = await _call_server("resources/list", None)
    assert len(res.resources) == 2
    prompts = await _call_server("prompts/list", None)
    assert len(prompts.prompts) == 2

    # Ensure no investment runs created by rejected calls.
    async with factory() as session:
        assert (await session.scalars(select(InvestmentRun))).all() == []


@pytest.mark.parametrize("ops", [False, True])
@pytest.mark.parametrize("inv", [False, True])
def test_http_app_passes_both_gates_and_keeps_loopback(
    db_env: tuple[Path, async_sessionmaker[AsyncSession], Settings],
    monkeypatch: pytest.MonkeyPatch,
    ops: bool,
    inv: bool,
) -> None:
    import ccas.mcp.http as mcp_http

    _db_path, _factory, base = db_env
    settings = base.model_copy(
        update={"mcp_enable_operations": ops, "mcp_enable_investments": inv}
    )
    captured: dict[str, Any] = {}
    real_create = mcp_http.create_server

    def _spy(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return real_create(**kwargs)

    monkeypatch.setattr(mcp_http, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_http, "create_server", _spy)
    mcp_http.create_http_app()

    assert captured == {"enable_operations": ops, "enable_investments": inv}

    bad_host = settings.model_copy(update={"mcp_http_host": "0.0.0.0"})
    monkeypatch.setattr(mcp_http, "get_settings", lambda: bad_host)
    with pytest.raises(ValueError, match="loopback"):
        mcp_http.create_http_app()


def test_investment_input_schemas_are_strict_and_normalized() -> None:
    dto = ListInvestmentStatementsInput(source_code=" yuanta_sec_monthly ")
    assert dto.source_code == "YUANTA_SEC_MONTHLY"
    with pytest.raises(ValidationError):
        ListInvestmentStatementsInput(source_code="bad!code")
    with pytest.raises(ValidationError):
        ListInvestmentStatementsInput(extra="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        GetInvestmentStatementTextInput(statement_id=1, limit=50_001)
    with pytest.raises(ValidationError):
        RetryInvestmentStatementInput(statement_id=1, force=True)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        RetryInvestmentStatementInput(statement_id=1, confirm="true")  # type: ignore[arg-type]


async def test_service_list_and_text_paging_masks_across_page_border(
    db_env: tuple[Path, async_sessionmaker[AsyncSession], Settings],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ccas.services.investments import (
        get_investment_statement_text,
        list_investment_statements,
    )

    _db_path, factory, base = db_env
    off_settings = base.model_copy(
        update={"brokers_config_path": tmp_path / "missing.yaml"}
    )
    raw_text = f"HEAD-{_PW_SENTINEL}-MID-{_NID_SENTINEL}-卡號4111111111111111-TAIL"

    async with factory() as session:
        await bc.store_pdf_password(session, off_settings, "YUANTA_SEC", _PW_SENTINEL)
        stmt = InvestmentStatement(
            source_code="YUANTA_SEC_MONTHLY",
            broker_code="YUANTA_SEC",
            document_type="monthly_statement",
            gmail_message_id=_MSG_ID_SENTINEL,
            gmail_part_id="1",
            message_date=datetime.now(UTC) - timedelta(days=1),
            subject=f"Statement {_PW_SENTINEL} {_NID_SENTINEL}",
            original_filename=f"{_NID_SENTINEL}.pdf",
            status=InvestmentStatementStatus.EXPORTED,
        )
        export_statement_text(
            stmt, off_settings.master_key_manager, raw_text, page_count=2
        )
        no_text_stmt = InvestmentStatement(
            source_code="YUANTA_SEC_MONTHLY",
            broker_code="YUANTA_SEC",
            document_type="monthly_statement",
            gmail_message_id="msg-no-text",
            gmail_part_id="body",
            message_date=datetime.now(UTC),
            subject="Notice",
            status=InvestmentStatementStatus.APP_ONLY,
        )
        bad_cipher = InvestmentStatement(
            source_code="YUANTA_SEC_MONTHLY",
            broker_code="YUANTA_SEC",
            document_type="monthly_statement",
            gmail_message_id="msg-bad-cipher",
            gmail_part_id="1",
            message_date=datetime.now(UTC) - timedelta(days=2),
            status=InvestmentStatementStatus.EXPORTED,
            encrypted_text="not-valid-fernet",
        )
        session.add_all([stmt, no_text_stmt, bad_cipher])
        await session.commit()
        stmt_id, no_text_id, bad_id = stmt.id, no_text_stmt.id, bad_cipher.id

        with caplog.at_level(logging.DEBUG):
            listed = await list_investment_statements(session, off_settings)
            listed_json = listed.payload.model_dump_json()
            _assert_no_leaks(listed_json)
            data = json.loads(listed_json)
            assert data["pagination"]["has_next"] is False
            for forbidden in (
                "gmail_message_id",
                "gmail_part_id",
                "error_reason",
                "encrypted_text",
                "gmail_filter",
            ):
                assert forbidden not in listed_json
            # Missing brokers.yaml yields null hint.
            assert all(item["password_rule_hint"] is None for item in data["data"])

            # Page across the masked text with small limit so secrets cross borders.
            assembled = ""
            offset = 0
            total_chars = None
            while True:
                page = await get_investment_statement_text(
                    session, off_settings, statement_id=stmt_id, offset=offset, limit=5
                )
                page_json = page.payload.model_dump_json()
                _assert_no_leaks(page_json)
                body = page.payload.data
                total_chars = body.total_chars
                assembled += body.text
                if body.next_offset is None:
                    break
                assert body.next_offset == offset + len(body.text)
                offset = body.next_offset

            assert total_chars == len(assembled)
            assert "[REDACTED_SECRET]" in assembled
            assert "[REDACTED_ID]" in assembled
            assert "[REDACTED_PAN]" in assembled
            _assert_no_leaks(assembled)

            # Distinct errors: unknown ID, no text stored, corrupt ciphertext.
            with pytest.raises(AgentQueryError) as e_missing:
                await get_investment_statement_text(
                    session, off_settings, statement_id=99999
                )
            assert e_missing.value.kind is QueryErrorKind.INVESTMENT_STATEMENT_NOT_FOUND

            with pytest.raises(AgentQueryError) as e_no_text:
                await get_investment_statement_text(
                    session, off_settings, statement_id=no_text_id
                )
            assert (
                e_no_text.value.kind
                is QueryErrorKind.INVESTMENT_STATEMENT_TEXT_NOT_AVAILABLE
            )

            with pytest.raises(AgentQueryError) as e_bad:
                await get_investment_statement_text(
                    session, off_settings, statement_id=bad_id
                )
            assert e_bad.value.kind is QueryErrorKind.INVESTMENT_TEXT_DECRYPT_FAILED
            assert e_bad.value.needs_human is True

    _assert_no_leaks(caplog.text)


async def test_retry_refusals_success_terminal_and_concurrency(
    db_env: tuple[Path, async_sessionmaker[AsyncSession], Settings],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ccas.services.investments import retry_investment_statement

    gmail_calls = 0

    def _no_gmail(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal gmail_calls
        gmail_calls += 1
        raise AssertionError("Gmail must not be called")

    monkeypatch.setattr("ccas.investments.collector.get_message", _no_gmail)
    monkeypatch.setattr("ccas.investments.collector.load_credentials", _no_gmail)

    _db_path, factory, settings = db_env

    # 1. Refused without confirm before touching DB.
    called_db = False

    def _boom_factory() -> Any:
        nonlocal called_db
        called_db = True
        raise AssertionError("DB must not be touched without confirm=True")

    with pytest.raises(AgentQueryError) as exc_info:
        await retry_investment_statement(
            _boom_factory,  # pyright: ignore[reportArgumentType]
            settings,
            statement_id=1,
            confirm=False,
        )
    assert exc_info.value.kind is QueryErrorKind.INVESTMENT_CONFIRMATION_REQUIRED
    assert called_db is False

    # Seed pending, terminal, and disabled-source statements.
    async with factory() as session:
        await bc.store_pdf_password(session, settings, "YUANTA_SEC", _PW_SENTINEL)
        pending = InvestmentStatement(
            source_code="YUANTA_SEC_MONTHLY",
            broker_code="YUANTA_SEC",
            document_type="monthly_statement",
            gmail_message_id=_MSG_ID_SENTINEL,
            gmail_part_id="1",
            subject=f"Monthly {_PW_SENTINEL}",
            status=InvestmentStatementStatus.PENDING,
        )
        terminal = InvestmentStatement(
            source_code="YUANTA_SEC_MONTHLY",
            broker_code="YUANTA_SEC",
            document_type="monthly_statement",
            gmail_message_id="msg-terminal",
            gmail_part_id="body",
            subject="App only",
            status=InvestmentStatementStatus.APP_ONLY,
        )
        disabled_src = InvestmentStatement(
            source_code="OTHER_DISABLED",
            broker_code="OTHER_SEC",
            document_type="monthly_statement",
            gmail_message_id="msg-other",
            gmail_part_id="1",
            status=InvestmentStatementStatus.PENDING,
        )
        session.add_all([pending, terminal, disabled_src])
        await session.commit()
        pending_id, terminal_id, disabled_id = (
            pending.id,
            terminal.id,
            disabled_src.id,
        )

    # 2. Invalid brokers.yaml
    bad_cfg = tmp_path / "bad_brokers.yaml"
    bad_cfg.write_text("enabled: [broken", encoding="utf-8")
    with pytest.raises(AgentQueryError) as e_cfg:
        await retry_investment_statement(
            factory,
            settings.model_copy(update={"brokers_config_path": bad_cfg}),
            statement_id=pending_id,
            confirm=True,
        )
    assert e_cfg.value.kind is QueryErrorKind.INVALID_BROKERS_CONFIG

    # 3. Collection switched off
    off_cfg = _write_brokers_yaml(tmp_path / "off_brokers.yaml", enabled=False)
    with pytest.raises(AgentQueryError) as e_off:
        await retry_investment_statement(
            factory,
            settings.model_copy(update={"brokers_config_path": off_cfg}),
            statement_id=pending_id,
            confirm=True,
        )
    assert e_off.value.kind is QueryErrorKind.INVESTMENTS_DISABLED

    # 4. Unknown statement
    with pytest.raises(AgentQueryError) as e_unk:
        await retry_investment_statement(
            factory, settings, statement_id=99999, confirm=True
        )
    assert e_unk.value.kind is QueryErrorKind.INVESTMENT_STATEMENT_NOT_FOUND

    # 5. Source missing / not enabled
    with pytest.raises(AgentQueryError) as e_src:
        await retry_investment_statement(
            factory, settings, statement_id=disabled_id, confirm=True
        )
    assert e_src.value.kind is QueryErrorKind.INVESTMENT_SOURCE_UNAVAILABLE

    # 6. No investment_runs created by any refusal
    async with factory() as session:
        assert (await session.scalars(select(InvestmentRun))).all() == []

    # 7. Active run refusal
    async with factory() as session:
        session.add(
            InvestmentRun(
                id="active-existing",
                job_id="active-existing",
                status=PipelineRunStatus.RUNNING,
                triggered_by="scheduler",
                params={},
                source_summary=[],
                started_at=datetime.now(UTC),
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()
    with pytest.raises(AgentQueryError) as e_active:
        await retry_investment_statement(
            factory, settings, statement_id=pending_id, confirm=True
        )
    assert e_active.value.kind is QueryErrorKind.INVESTMENT_RUN_ALREADY_RUNNING
    async with factory() as session:
        assert len((await session.scalars(select(InvestmentRun))).all()) == 1
        row = await session.get(InvestmentRun, "active-existing")
        assert row is not None
        row.status = PipelineRunStatus.SUCCEEDED
        await session.commit()

    # 8. Terminal statement is not collected again
    term_res = await retry_investment_statement(
        factory,
        settings,
        statement_id=terminal_id,
        confirm=True,
        gmail_service=object(),
    )
    assert term_res.payload.data.status == "succeeded"
    assert term_res.payload.data.statement.status == "app_only"
    assert gmail_calls == 0

    # 9. Successful retry with fake Gmail service
    pdf_bytes = _build_encrypted_pdf(
        f"Exported {_PW_SENTINEL} {_NID_SENTINEL}", _PW_SENTINEL
    )
    monkeypatch.setattr(
        "ccas.investments.collector.get_message",
        lambda _svc, msg_id: GmailMessage(
            message_id=msg_id,
            message_date=datetime.now(UTC),
            subject=f"Monthly {_PW_SENTINEL}",
            pdf_attachments=(
                GmailAttachmentMeta(
                    message_id=msg_id,
                    message_date=datetime.now(UTC),
                    attachment_id="att-1",
                    part_id="1",
                    filename="stmt.pdf",
                    size=len(pdf_bytes),
                ),
            ),
        ),
    )
    monkeypatch.setattr(
        "ccas.investments.collector.download_attachment",
        lambda _svc, _msg_id, _att_id: pdf_bytes,
    )
    with caplog.at_level(logging.DEBUG):
        ok_res = await retry_investment_statement(
            factory,
            settings,
            statement_id=pending_id,
            confirm=True,
            gmail_service=object(),
        )
    _assert_no_leaks(caplog.text)
    ok_json = ok_res.payload.model_dump_json()
    _assert_no_leaks(ok_json)
    assert ok_res.payload.data.status == "succeeded"
    assert ok_res.payload.data.statement.status == "exported"
    assert ok_res.payload.data.error_message is None
    async with factory() as session:
        stored_run = await session.get(InvestmentRun, ok_res.payload.data.run_id)
        assert stored_run is not None
        assert stored_run.triggered_by == "mcp"
        # Credit card tables untouched
        assert (await session.scalars(select(Bill))).all() == []
        assert (await session.scalars(select(Transaction))).all() == []

    # 10. Two simultaneous retries in one process do not both start
    release = asyncio.Event()

    async def _slow_collector(*_args: Any, **_kwargs: Any) -> Any:
        from ccas.investments.collector import CollectionResult

        await release.wait()
        return CollectionResult(source_summary=[])

    # Reset pending row for concurrency test
    async with factory() as session:
        p = await session.get(InvestmentStatement, pending_id)
        assert p is not None
        p.status = InvestmentStatementStatus.FAILED
        await session.commit()

    tasks = [
        asyncio.create_task(
            retry_investment_statement(
                factory,
                settings,
                statement_id=pending_id,
                confirm=True,
                collector=_slow_collector,
            )
        )
        for _ in range(2)
    ]
    try:
        # Only a refused call can finish while the collector is held.
        await asyncio.wait(
            tasks, timeout=HANG_GUARD_SECONDS, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    refused = [r for r in results if isinstance(r, AgentQueryError)]
    assert [r.kind for r in refused] == [QueryErrorKind.INVESTMENT_RUN_ALREADY_RUNNING]


def test_cli_get_investment_statement_text_and_no_new_collect_flags(
    db_env: tuple[Path, async_sessionmaker[AsyncSession], Settings],
) -> None:
    from unittest.mock import patch

    _db_path, factory, settings = db_env

    # No new option on collect-investments.
    collect_opts = {param.name for param in cli.commands["collect-investments"].params}
    assert collect_opts == {"source_code", "statement_id", "force", "year", "month"}

    async def _seed() -> int:
        async with factory() as session:
            await bc.store_pdf_password(session, settings, "YUANTA_SEC", _PW_SENTINEL)
            row = InvestmentStatement(
                source_code="YUANTA_SEC_MONTHLY",
                broker_code="YUANTA_SEC",
                document_type="monthly_statement",
                gmail_message_id=_MSG_ID_SENTINEL,
                gmail_part_id="1",
                subject=f"S {_PW_SENTINEL}",
                original_filename=f"{_NID_SENTINEL}.pdf",
                status=InvestmentStatementStatus.EXPORTED,
            )
            export_statement_text(
                row,
                settings.master_key_manager,
                f"hello {_PW_SENTINEL} {_NID_SENTINEL}",
                page_count=1,
            )
            session.add(row)
            await session.commit()
            return row.id

    stmt_id = asyncio.run(_seed())

    def _invoke(args: list[str]) -> Any:
        with (
            patch("ccas.investments.cli.get_settings", return_value=settings),
            patch("ccas.config.get_settings", return_value=settings),
            patch("ccas.storage.database.get_settings", return_value=settings),
        ):
            from ccas.storage.database import get_engine, get_session_factory

            get_engine.cache_clear()
            get_session_factory.cache_clear()
            try:
                return CliRunner().invoke(cli, args)
            finally:
                get_engine.cache_clear()
                get_session_factory.cache_clear()

    res = _invoke(
        [
            "get-investment-statement-text",
            str(stmt_id),
            "--offset",
            "0",
            "--limit",
            "200",
        ]
    )
    assert res.exit_code == 0, res.output
    _assert_no_leaks(res.stdout)
    payload = json.loads(res.stdout)
    assert "[REDACTED_SECRET]" in payload["data"]["text"]
    assert "[REDACTED_ID]" in payload["data"]["text"]
    assert payload["data"]["next_offset"] is None

    missing = _invoke(["get-investment-statement-text", "99999"])
    assert missing.exit_code == 2
    assert json.loads(missing.stdout)["code"] == "resource_not_found"


async def test_service_invalid_config_hint_broken_secrets_and_failed_retry_sanitized(
    db_env: tuple[Path, async_sessionmaker[AsyncSession], Settings],
    tmp_path: Path,
) -> None:
    from ccas.services.investments import (
        get_investment_statement_text,
        list_investment_statements,
        retry_investment_statement,
    )

    _db_path, factory, settings = db_env
    bad_cfg = tmp_path / "invalid.yaml"
    bad_cfg.write_text("enabled: [broken", encoding="utf-8")
    bad_settings = settings.model_copy(update={"brokers_config_path": bad_cfg})

    async with factory() as session:
        row = InvestmentStatement(
            source_code="YUANTA_SEC_MONTHLY",
            broker_code="YUANTA_SEC",
            document_type="monthly_statement",
            gmail_message_id="msg-hint",
            gmail_part_id="1",
            status=InvestmentStatementStatus.PASSWORD_MISSING,
        )
        session.add(row)
        await session.commit()
        row_id = row.id

        listed = await list_investment_statements(session, bad_settings)
        assert listed.payload.data[0].password_rule_hint is None

    # Failed retry must not leak raw error_message or source_summary.
    async def _failing_collector(*_args: Any, **_kwargs: Any) -> Any:
        from ccas.investments.collector import CollectionResult

        return CollectionResult(
            source_summary=[
                {
                    "source_code": "YUANTA_SEC_MONTHLY",
                    "found": 1,
                    "new": 0,
                    "skipped": 0,
                    "status_counts": {},
                    "error": f"RAW_ERROR {_PW_SENTINEL} {_FILTER_SENTINEL}",
                }
            ]
        )

    failed_res = await retry_investment_statement(
        factory,
        settings,
        statement_id=row_id,
        confirm=True,
        collector=_failing_collector,
    )
    failed_json = failed_res.payload.model_dump_json()
    _assert_no_leaks(failed_json)
    assert "RAW_ERROR" not in failed_json
    assert failed_res.payload.data.status == "failed"
    assert failed_res.payload.data.error_message is not None

    # Broken secret store fails closed on list.
    async with factory() as session:
        session.add(
            BankSecret(bank_code="BROKEN", encrypted_password="invalid-ciphertext")
        )
        await session.commit()
        with pytest.raises(AgentQueryError) as exc_info:
            await list_investment_statements(session, settings)
        assert exc_info.value.kind is QueryErrorKind.REDACTION_SECRETS_UNAVAILABLE
        with pytest.raises(AgentQueryError) as text_info:
            await get_investment_statement_text(session, settings, statement_id=row_id)
        assert text_info.value.kind is QueryErrorKind.REDACTION_SECRETS_UNAVAILABLE


def test_tool_descriptor_cache_key_covers_both_gates() -> None:
    from ccas.mcp.server import _tool_descriptor_cache

    counts = {
        (ops, inv): len(_tool_descriptor_cache(ops, inv))
        for ops in (False, True)
        for inv in (False, True)
    }
    assert counts == {
        (False, False): 6,
        (True, False): 8,
        (False, True): 8,
        (True, True): 11,
    }


async def test_mcp_calls_return_masked_statement_data(
    db_env: tuple[Path, async_sessionmaker[AsyncSession], Settings],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import ccas.mcp.server as mcp_server

    _db_path, factory, base = db_env
    settings = base.model_copy(
        update={"mcp_enable_operations": True, "mcp_enable_investments": True}
    )
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "get_session_factory", lambda: factory)
    async with factory() as session:
        await bc.store_pdf_password(session, settings, "YUANTA_SEC", _PW_SENTINEL)
        row = InvestmentStatement(
            source_code="YUANTA_SEC_MONTHLY",
            broker_code="YUANTA_SEC",
            document_type="monthly_statement",
            gmail_message_id=_MSG_ID_SENTINEL,
            gmail_part_id="1",
            subject=f"S {_PW_SENTINEL}",
            original_filename=f"{_NID_SENTINEL}.pdf",
        )
        export_statement_text(
            row,
            settings.master_key_manager,
            f"hello {_PW_SENTINEL} {_NID_SENTINEL}",
            page_count=1,
        )
        session.add(row)
        await session.commit()
        row_id = row.id

    with caplog.at_level(logging.DEBUG):
        for name, args, is_error in (
            (
                "list_investment_statements",
                {"source_code": "yuanta_sec_monthly"},
                False,
            ),
            ("get_investment_statement_text", {"statement_id": row_id}, False),
            ("retry_investment_statement", {"statement_id": row_id}, True),
            (
                "retry_investment_statement",
                {"statement_id": row_id, "confirm": True},
                False,
            ),
        ):
            result = await _call_server(
                "tools/call", types.CallToolRequestParams(name=name, arguments=args)
            )
            assert bool(result.is_error) is is_error, name
            wire = result.model_dump_json()
            _assert_no_leaks(wire)
            if not is_error:
                assert f'"id":{row_id}' in json.dumps(
                    result.structured_content, separators=(",", ":")
                )
    _assert_no_leaks(caplog.text)
    assert capsys.readouterr().out == ""
