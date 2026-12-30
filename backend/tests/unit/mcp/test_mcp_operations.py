"""Unit and handler-contract tests for opt-in MCP operational tools (#311)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.config import Settings
from ccas.ingestor.auth import record_gmail_auth_error
from ccas.ingestor.gmail_connection import ConnectionStatus
from ccas.pipeline.options import PipelineOptions
from ccas.pipeline.summary import (
    FailedItem,
    NotifySummary,
    PipelineSummary,
    StageSummary,
)
from ccas.storage.models import (
    BankConfig,
    Base,
    PipelineRun,
    PipelineRunStatus,
    PipelineRunTerminalReason,
)
from ccas.storage.oauth_secrets import write_encrypted_token_file
from ccas.storage.secrets import MasterKeyManager

_READ_TOOLS = (
    "list_bills",
    "get_bill",
    "query_transactions",
    "get_payment_due",
    "budget_status",
    "pipeline_status",
)
_OPERATION_TOOLS = ("gmail_auth_status", "trigger_bank_pipeline")
_METHOD_NOT_FOUND = -32601

_ACCESS_TOKEN_SENTINEL = "ya29.access-token-secret-sentinel"
_REFRESH_TOKEN_SENTINEL = "1//0g-refresh-token-secret-sentinel"
_CLIENT_SECRET_SENTINEL = "GOCSPX-client-secret-sentinel"
_RAW_ERROR_SENTINEL = "password=super-secret-value-4111111111111111"


@pytest.fixture
async def db_session_factory(
    tmp_path: Path,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    db_path = tmp_path / "mcp-ops.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _make_settings(tmp_path: Path, *, enable_operations: bool = False) -> Settings:
    return Settings(
        _env_file=None,
        api_token="test-api-token",
        mcp_enable_operations=enable_operations,
        master_key_path=tmp_path / "master.key",
        gmail_credentials_path=str(tmp_path / "credentials.json"),
        gmail_token_path=str(tmp_path / "token.json"),
    )


def _write_encrypted_token(settings: Settings) -> None:
    manager = MasterKeyManager(settings.master_key_path)
    payload = {
        "token": _ACCESS_TOKEN_SENTINEL,
        "refresh_token": _REFRESH_TOKEN_SENTINEL,
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "test-client-id.apps.googleusercontent.com",
        "client_secret": _CLIENT_SECRET_SENTINEL,
        "scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
        "email": "operator@example.com",
    }
    write_encrypted_token_file(
        Path(settings.gmail_token_path),
        json.dumps(payload),
        manager,
    )


async def _call_server(
    method: str,
    params: Any,
    *,
    enable_operations: bool | None = None,
) -> Any:
    from ccas.mcp.server import create_server

    server = create_server(enable_operations=enable_operations)
    entry = server.get_request_handler(method)
    assert entry is not None, f"{method} is not registered"
    return await entry.handler(None, params)  # pyright: ignore[reportArgumentType]


def _assert_no_secrets(text: str) -> None:
    for sentinel in (
        _ACCESS_TOKEN_SENTINEL,
        _REFRESH_TOKEN_SENTINEL,
        _CLIENT_SECRET_SENTINEL,
        _RAW_ERROR_SENTINEL,
        "super-secret-value",
        "4111111111111111",
    ):
        assert sentinel not in text


def test_settings_mcp_enable_operations_defaults_to_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("API_TOKEN", "test-token")
    monkeypatch.delenv("MCP_ENABLE_OPERATIONS", raising=False)

    settings = Settings(_env_file=None)

    assert settings.mcp_enable_operations is False


def test_settings_mcp_enable_operations_reads_true_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("API_TOKEN", "test-token")
    monkeypatch.setenv("MCP_ENABLE_OPERATIONS", "true")

    settings = Settings(_env_file=None)

    assert settings.mcp_enable_operations is True


async def test_default_server_exposes_only_six_reads_and_rejects_operations(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ccas.mcp.server as mcp_server

    settings = _make_settings(tmp_path, enable_operations=False)
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "get_session_factory", lambda: db_session_factory)

    listed = await _call_server("tools/list", None)
    assert tuple(tool.name for tool in listed.tools) == _READ_TOOLS

    for tool_name, args in (
        ("gmail_auth_status", {}),
        ("trigger_bank_pipeline", {"bank_code": "CTBC", "confirm": True}),
    ):
        with pytest.raises(MCPError) as exc_info:
            await _call_server(
                "tools/call",
                types.CallToolRequestParams(name=tool_name, arguments=args),
            )
        assert exc_info.value.code == _METHOD_NOT_FOUND

    async with db_session_factory() as session:
        runs = (await session.execute(select(PipelineRun))).scalars().all()
    assert runs == []


async def test_enabled_server_lists_eight_tools_with_expected_annotations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ccas.mcp.server as mcp_server

    settings = _make_settings(tmp_path, enable_operations=True)
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)

    listed = await _call_server("tools/list", None)
    tools = {tool.name: tool for tool in listed.tools}
    assert tuple(tools) == _READ_TOOLS + _OPERATION_TOOLS

    for tool in tools.values():
        jsonschema.Draft202012Validator.check_schema(tool.input_schema)
        jsonschema.Draft202012Validator.check_schema(tool.output_schema)

    for name in _READ_TOOLS:
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False
        assert annotations.idempotent_hint is True

    for name in _OPERATION_TOOLS:
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is False
        assert annotations.idempotent_hint is False


async def test_gmail_auth_status_reports_invalid_grant_without_leaking_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ccas.mcp.server as mcp_server
    import ccas.services.operations as ops

    settings = _make_settings(tmp_path, enable_operations=True)
    _write_encrypted_token(settings)
    recorded_at = datetime(2026, 4, 2, 10, 30, 0, tzinfo=UTC)
    record_gmail_auth_error(
        Path(settings.gmail_token_path),
        f"invalid_grant: {_REFRESH_TOKEN_SENTINEL} {_CLIENT_SECRET_SENTINEL}",
        now=recorded_at,
    )

    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(ops, "get_settings", lambda: settings)

    result = await _call_server(
        "tools/call",
        types.CallToolRequestParams(name="gmail_auth_status", arguments={}),
    )
    assert result.is_error is not True
    payload = result.structured_content
    assert payload == {
        "data": {
            "connected": True,
            "credential_valid": False,
            "email": "operator@example.com",
            "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
            "last_auth_error": "invalid_grant",
            "last_auth_error_at": "2026-04-02T10:30:00Z",
        }
    }
    _assert_no_secrets(json.dumps(payload))
    _assert_no_secrets(result.content[0].text)


@pytest.mark.parametrize("verify", [False, True])
async def test_gmail_auth_status_needs_no_web_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verify: bool
) -> None:
    from ccas.services.operations import get_gmail_auth_status

    settings = _make_settings(tmp_path, enable_operations=True)
    _write_encrypted_token(settings)
    record_gmail_auth_error(settings.gmail_token_path, "invalid_grant")
    refreshes = 0

    def unexpected_callback_url(self: Settings) -> str:
        raise AssertionError("Gmail status must not require Web OAuth configuration")

    def refresh(self: Any, request: Any) -> None:
        nonlocal refreshes
        refreshes += 1
        self.token = "refreshed-token"

    monkeypatch.setattr(Settings, "get_public_base_url", unexpected_callback_url)
    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", refresh)

    projection = await get_gmail_auth_status(settings=settings, verify=verify)
    status = projection.payload.data
    assert refreshes == int(verify)
    assert status.connected
    assert status.email == "operator@example.com"
    assert status.credential_valid is verify
    assert status.last_auth_error == (None if verify else "invalid_grant")
    _assert_no_secrets(projection.payload.model_dump_json())
    assert "refreshed-token" not in projection.payload.model_dump_json()


async def test_gmail_auth_status_verify_true_calls_verify_status() -> None:
    from ccas.services.operations import get_gmail_auth_status

    class _FakeGmailService:
        def __init__(self) -> None:
            self.verify_called = False
            self.get_called = False

        def get_status(self) -> ConnectionStatus:
            self.get_called = True
            return ConnectionStatus(connected=True, credential_valid=False)

        async def verify_status(self) -> ConnectionStatus:
            self.verify_called = True
            return ConnectionStatus(
                connected=True,
                credential_valid=True,
                email="verified@example.com",
                granted_scopes=["https://www.googleapis.com/auth/gmail.readonly"],
                last_auth_error=None,
                last_auth_error_at=None,
            )

    fake = _FakeGmailService()
    projection = await get_gmail_auth_status(
        verify=True,
        gmail_service=fake,  # type: ignore[arg-type]
    )
    assert fake.verify_called is True
    assert fake.get_called is False
    assert projection.payload.model_dump(mode="json") == {
        "data": {
            "connected": True,
            "credential_valid": True,
            "email": "verified@example.com",
            "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
            "last_auth_error": None,
            "last_auth_error_at": None,
        }
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"bank_code": "CTBC"},
        {"bank_code": "CTBC", "confirm": False},
    ],
)
async def test_trigger_bank_pipeline_without_confirm_rejects_without_db_mutation(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
) -> None:
    import ccas.mcp.server as mcp_server
    import ccas.services.operations as ops

    settings = _make_settings(tmp_path, enable_operations=True)
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "get_session_factory", lambda: db_session_factory)

    called = False

    async def _fail_if_called(*_args: Any, **_kwargs: Any) -> PipelineSummary:
        nonlocal called
        called = True
        raise AssertionError("run_pipeline must not execute without confirm=true")

    monkeypatch.setattr(ops, "run_pipeline", _fail_if_called)

    result = await _call_server(
        "tools/call",
        types.CallToolRequestParams(name="trigger_bank_pipeline", arguments=arguments),
    )
    assert result.is_error is True
    assert result.structured_content is None
    error = json.loads(result.content[0].text)
    assert error["code"] == "invalid_argument"
    assert "confirm=true" in error["message"]
    assert called is False

    async with db_session_factory() as session:
        runs = (await session.execute(select(PipelineRun))).scalars().all()
    assert runs == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"bank_code": "", "confirm": True},
        {"bank_code": "   ", "confirm": True},
        {"bank_code": "CTBC,CUB", "confirm": True},
        {"bank_code": "*", "confirm": True},
        {"bank_code": "A" * 33, "confirm": True},
        {
            "bank_code": "CTBC",
            "from_stage": "parse",
            "to_stage": "ingest",
            "confirm": True,
        },
        {"bank_code": "CTBC", "confirm": "true"},
    ],
)
async def test_trigger_bank_pipeline_rejects_invalid_inputs_without_db_mutation(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
) -> None:
    import ccas.mcp.server as mcp_server

    settings = _make_settings(tmp_path, enable_operations=True)
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "get_session_factory", lambda: db_session_factory)

    result = await _call_server(
        "tools/call",
        types.CallToolRequestParams(name="trigger_bank_pipeline", arguments=arguments),
    )
    assert result.is_error is True
    assert result.structured_content is None
    error = json.loads(result.content[0].text)
    assert error["code"] == "invalid_argument"

    async with db_session_factory() as session:
        runs = (await session.execute(select(PipelineRun))).scalars().all()
    assert runs == []


async def _seed_bank_config(
    db_session_factory: async_sessionmaker[AsyncSession],
    bank_code: str = "CTBC",
) -> None:
    async with db_session_factory() as session:
        session.add(
            BankConfig(
                bank_code=bank_code,
                bank_name=f"{bank_code} Bank",
                gmail_filter=f"from:{bank_code.lower()}@example.com",
            )
        )
        await session.commit()


async def test_trigger_bank_pipeline_confirm_true_persists_mcp_run_and_safe_result(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ccas.mcp.server as mcp_server
    import ccas.services.operations as ops

    await _seed_bank_config(db_session_factory, "CTBC")
    settings = _make_settings(tmp_path, enable_operations=True)
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "get_session_factory", lambda: db_session_factory)

    captured_options: list[PipelineOptions | None] = []

    async def _fake_run_pipeline(
        _session: AsyncSession,
        options: PipelineOptions | None = None,
        progress_reporter: Any = None,
        *,
        lease: Any,
        notify_job: Any,
    ) -> PipelineSummary:
        captured_options.append(options)
        assert progress_reporter is not None
        assert callable(notify_job)
        await progress_reporter.stage_finished(
            "parse",
            ok=2,
            fail=0,
            elapsed_ms=15,
            counts={"parsed": 2},
            errors=[],
        )
        return PipelineSummary(
            stages=(StageSummary(stage="parse", counts={"parsed": 2}, errors=[]),),
            total_seconds=0.42,
            failures=(),
        )

    async def _fake_notify(*_args: Any, **_kwargs: Any) -> NotifySummary:
        return NotifySummary()

    monkeypatch.setattr(ops, "run_pipeline", _fake_run_pipeline)
    monkeypatch.setattr("ccas.bot.job.run_notify_job", _fake_notify)

    result = await _call_server(
        "tools/call",
        types.CallToolRequestParams(
            name="trigger_bank_pipeline",
            arguments={
                "bank_code": "ctbc",
                "from_stage": "parse",
                "to_stage": "classify",
                "force": True,
                "year": 2026,
                "month": 3,
                "confirm": True,
            },
        ),
    )
    assert result.is_error is not True
    assert captured_options == [
        PipelineOptions(
            force=True,
            bank_code="CTBC",
            year=2026,
            month=3,
            from_stage="parse",
            to_stage="classify",
        )
    ]

    payload = result.structured_content
    assert payload is not None
    data = payload["data"]
    assert data["bank_code"] == "CTBC"
    assert data["status"] == "succeeded"
    assert data["terminal_reason"] == "succeeded"
    assert data["total_seconds"] == 0.42
    assert data["error_message"] is None
    assert data["stages"] == [
        {
            "stage": "parse",
            "ok": 2,
            "fail": 0,
            "counts": {"parsed": 2},
            "errors": [],
        }
    ]

    async with db_session_factory() as session:
        runs = (await session.execute(select(PipelineRun))).scalars().all()
    assert len(runs) == 1
    run = runs[0]
    assert run.id == data["run_id"]
    assert run.job_id == data["run_id"]
    assert run.triggered_by == "mcp"
    assert run.status == PipelineRunStatus.SUCCEEDED
    assert run.terminal_reason == PipelineRunTerminalReason.SUCCEEDED
    assert run.params == {
        "force": True,
        "bank_code": "CTBC",
        "year": 2026,
        "month": 3,
        "from_stage": "parse",
        "to_stage": "classify",
    }
    assert len(run.stage_summary) == 1
    assert run.stage_summary[0]["stage"] == "parse"


async def test_trigger_bank_pipeline_redacts_stage_errors_in_result(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from ccas.services.operations import trigger_bank_pipeline

    await _seed_bank_config(db_session_factory, "CTBC")

    async def _failing_pipeline(
        session: AsyncSession,
        options: PipelineOptions | None = None,
        progress_reporter: Any = None,
        *,
        lease: Any,
        notify_job: Any,
    ) -> PipelineSummary:
        del session, options
        assert progress_reporter is not None
        assert callable(notify_job)
        return PipelineSummary(
            stages=(
                StageSummary(
                    stage="parse",
                    counts={"failed": 1},
                    errors=[_RAW_ERROR_SENTINEL],
                ),
            ),
            total_seconds=0.1,
            failures=(FailedItem(item_id="parse:0", error=_RAW_ERROR_SENTINEL),),
        )

    async def _fake_notify(*_args: Any, **_kwargs: Any) -> NotifySummary:
        return NotifySummary()

    projection = await trigger_bank_pipeline(
        db_session_factory,
        bank_code="CTBC",
        confirm=True,
        pipeline_runner=_failing_pipeline,
        notify_job=_fake_notify,
    )
    payload_text = projection.payload.model_dump_json()
    _assert_no_secrets(payload_text)
    data = projection.payload.model_dump(mode="json")["data"]
    assert data["status"] == "failed"
    assert data["terminal_reason"] == "stage_failure"
    assert data["error_message"] is not None
    assert data["stages"][0]["fail"] == 1
    assert len(data["stages"][0]["errors"]) == 1


async def test_trigger_bank_pipeline_persists_worker_exception_on_crash(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from ccas.services.operations import trigger_bank_pipeline

    await _seed_bank_config(db_session_factory, "CTBC")

    async def _crashing_pipeline(
        session: AsyncSession,
        options: PipelineOptions | None = None,
        progress_reporter: Any = None,
        *,
        lease: Any,
        notify_job: Any,
    ) -> PipelineSummary:
        del session, options, progress_reporter, notify_job
        raise RuntimeError(_RAW_ERROR_SENTINEL)

    async def _fake_notify(*_args: Any, **_kwargs: Any) -> NotifySummary:
        return NotifySummary()

    with pytest.raises(RuntimeError):
        await trigger_bank_pipeline(
            db_session_factory,
            bank_code="CTBC",
            confirm=True,
            pipeline_runner=_crashing_pipeline,
            notify_job=_fake_notify,
        )

    async with db_session_factory() as session:
        run = (await session.execute(select(PipelineRun))).scalar_one()
    assert run.triggered_by == "mcp"
    assert run.status == PipelineRunStatus.FAILED
    assert run.terminal_reason == PipelineRunTerminalReason.WORKER_EXCEPTION


def test_operation_input_schemas_forbid_extra_and_enforce_strict_types() -> None:
    from ccas.services.schemas import GmailAuthStatusInput, TriggerBankPipelineInput

    with pytest.raises(ValidationError):
        GmailAuthStatusInput(unexpected=True)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        GmailAuthStatusInput(verify=1)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        TriggerBankPipelineInput(bank_code="CTBC", extra_field="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        TriggerBankPipelineInput(bank_code="CTBC", confirm="true")  # type: ignore[arg-type]


async def test_trigger_bank_pipeline_rejects_unknown_bank_without_db_mutation(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from ccas.services.operations import trigger_bank_pipeline
    from ccas.services.query_errors import AgentQueryError, QueryErrorKind

    called = False

    async def _fail_if_called(*_args: Any, **_kwargs: Any) -> PipelineSummary:
        nonlocal called
        called = True
        raise AssertionError("run_pipeline must not execute for unknown bank")

    async def _fake_notify(*_args: Any, **_kwargs: Any) -> NotifySummary:
        return NotifySummary()

    with pytest.raises(AgentQueryError) as exc_info:
        await trigger_bank_pipeline(
            db_session_factory,
            bank_code="UNKNOWN",
            confirm=True,
            pipeline_runner=_fail_if_called,
            notify_job=_fake_notify,
        )

    assert exc_info.value.kind is QueryErrorKind.INVALID_ARGUMENT
    assert called is False
    async with db_session_factory() as session:
        runs = (await session.execute(select(PipelineRun))).scalars().all()
    assert runs == []


async def test_trigger_bank_pipeline_rejects_when_another_run_is_running(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from ccas.pipeline.run_lock import hold_pipeline_lock
    from ccas.services.operations import trigger_bank_pipeline
    from ccas.services.query_errors import AgentQueryError, QueryErrorKind

    await _seed_bank_config(db_session_factory, "CTBC")
    running = PipelineRun(
        id="existing-running-run",
        job_id="existing-running-run",
        status=PipelineRunStatus.RUNNING,
        triggered_by="api",
        params={"bank_code": "CTBC"},
        stage_summary=[],
    )

    async def _fake_notify(*_args: Any, **_kwargs: Any) -> NotifySummary:
        return NotifySummary()

    async def _fail_if_called(*_args: Any, **_kwargs: Any) -> PipelineSummary:
        raise AssertionError("run_pipeline must not execute while another is RUNNING")

    async with hold_pipeline_lock(db_session_factory, wait_seconds=0):
        async with db_session_factory() as session:
            session.add(running)
            await session.commit()
        with pytest.raises(AgentQueryError) as exc_info:
            await trigger_bank_pipeline(
                db_session_factory,
                bank_code="CTBC",
                confirm=True,
                pipeline_runner=_fail_if_called,
                notify_job=_fake_notify,
            )

    assert exc_info.value.kind is QueryErrorKind.PIPELINE_ALREADY_RUNNING
    async with db_session_factory() as session:
        runs = (await session.execute(select(PipelineRun))).scalars().all()
    assert [r.id for r in runs] == ["existing-running-run"]


async def test_trigger_bank_pipeline_rejects_concurrent_in_process_trigger(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from ccas.services.operations import trigger_bank_pipeline
    from ccas.services.query_errors import AgentQueryError, QueryErrorKind

    await _seed_bank_config(db_session_factory, "CTBC")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _blocking_pipeline(
        session: AsyncSession,
        options: PipelineOptions | None = None,
        progress_reporter: Any = None,
        *,
        lease: Any,
        notify_job: Any,
    ) -> PipelineSummary:
        del session, options, progress_reporter, notify_job
        entered.set()
        await release.wait()
        return PipelineSummary(stages=(), total_seconds=0.01, failures=())

    async def _fake_notify(*_args: Any, **_kwargs: Any) -> NotifySummary:
        return NotifySummary()

    first = asyncio.create_task(
        trigger_bank_pipeline(
            db_session_factory,
            bank_code="CTBC",
            confirm=True,
            pipeline_runner=_blocking_pipeline,
            notify_job=_fake_notify,
        )
    )
    await entered.wait()

    try:
        with pytest.raises(AgentQueryError) as exc_info:
            await trigger_bank_pipeline(
                db_session_factory,
                bank_code="CTBC",
                confirm=True,
                pipeline_runner=_blocking_pipeline,
                notify_job=_fake_notify,
            )
        assert exc_info.value.kind is QueryErrorKind.PIPELINE_ALREADY_RUNNING
    finally:
        release.set()
        await first

    async with db_session_factory() as session:
        runs = (await session.execute(select(PipelineRun))).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == PipelineRunStatus.SUCCEEDED
