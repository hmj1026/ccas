"""Unit tests for MCP server on-disk version mismatch hint (#339)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from mcp import types
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ccas.mcp import server as mcp_server
from ccas.storage.models import Base
from tests.conftest import build_test_settings


@pytest.fixture
async def db_session_factory(
    tmp_path: Path,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    db_path = tmp_path / "mcp-version-hint.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def _reset_version_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "_version_warning_logged", False)
    monkeypatch.setattr(mcp_server, "_version_unreadable_logged", False)


async def _call_payment_due(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    settings = build_test_settings(
        master_key_path=tmp_path / "master.key",
        gmail_credentials_path=str(tmp_path / "credentials.json"),
        gmail_token_path=str(tmp_path / "token.json"),
    )
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "get_session_factory", lambda: db_session_factory)
    return await mcp_server._on_call_tool(
        None,
        types.CallToolRequestParams(name="get_payment_due", arguments={}),
    )


async def test_no_hint_when_installed_version_matches(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version_file = tmp_path / "__init__.py"
    version_file.write_text(
        f'__version__ = "{mcp_server._STARTUP_VERSION}"\n', encoding="utf-8"
    )
    monkeypatch.setattr(mcp_server, "_VERSION_FILE", version_file)

    result = await _call_payment_due(tmp_path, db_session_factory, monkeypatch)

    assert len(result.content) == 1


async def test_tool_result_carries_reconnect_hint_when_disk_version_differs(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version_file = tmp_path / "__init__.py"
    version_file.write_text(
        f'__version__ = "{mcp_server._STARTUP_VERSION}"\n', encoding="utf-8"
    )
    monkeypatch.setattr(mcp_server, "_VERSION_FILE", version_file)
    baseline = await _call_payment_due(tmp_path, db_session_factory, monkeypatch)

    version_file.write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    result = await _call_payment_due(tmp_path, db_session_factory, monkeypatch)

    assert len(result.content) == 2
    assert result.content[0].text == baseline.content[0].text
    assert result.structured_content == baseline.structured_content
    hint = result.content[1].text
    assert "9.9.9" in hint
    assert mcp_server._STARTUP_VERSION in hint
    assert "reconnect" in hint


async def test_hint_is_logged_once_and_never_written_to_stdout(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    version_file = tmp_path / "__init__.py"
    version_file.write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    monkeypatch.setattr(mcp_server, "_VERSION_FILE", version_file)

    with caplog.at_level(logging.WARNING, logger="ccas.mcp.server"):
        for _ in range(3):
            result = await _call_payment_due(tmp_path, db_session_factory, monkeypatch)
            assert len(result.content) == 2

    warnings = [
        rec
        for rec in caplog.records
        if "MCP server version mismatch" in rec.getMessage()
    ]
    assert len(warnings) == 1
    assert capsys.readouterr().out == ""


async def test_error_results_do_not_carry_the_hint(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version_file = tmp_path / "__init__.py"
    version_file.write_text('__version__ = "9.9.9"\n', encoding="utf-8")
    monkeypatch.setattr(mcp_server, "_VERSION_FILE", version_file)
    settings = build_test_settings(
        master_key_path=tmp_path / "master.key",
        gmail_credentials_path=str(tmp_path / "credentials.json"),
        gmail_token_path=str(tmp_path / "token.json"),
    )
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "get_session_factory", lambda: db_session_factory)

    result = await mcp_server._on_call_tool(
        None,
        types.CallToolRequestParams(name="pipeline_status", arguments={}),
    )

    assert result.is_error is True
    assert len(result.content) == 1


async def _assert_unreadable_version_skips_hint_and_logs_once(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    content: str | None,
) -> None:
    version_file = tmp_path / "__init__.py"
    if content is not None:
        version_file.write_text(content, encoding="utf-8")
    monkeypatch.setattr(mcp_server, "_VERSION_FILE", version_file)

    with caplog.at_level(logging.WARNING, logger="ccas.mcp.server"):
        first = await _call_payment_due(tmp_path, db_session_factory, monkeypatch)
        second = await _call_payment_due(tmp_path, db_session_factory, monkeypatch)

    assert len(first.content) == 1
    assert len(second.content) == 1
    warnings = [
        rec for rec in caplog.records if "MCP version check skipped" in rec.getMessage()
    ]
    assert len(warnings) == 1


async def test_no_hint_when_version_file_is_missing(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _assert_unreadable_version_skips_hint_and_logs_once(
        tmp_path, db_session_factory, monkeypatch, caplog, None
    )


async def test_no_hint_when_version_line_is_absent(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _assert_unreadable_version_skips_hint_and_logs_once(
        tmp_path,
        db_session_factory,
        monkeypatch,
        caplog,
        '"""no version here"""\n',
    )


async def test_no_hint_when_version_lines_disagree(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _assert_unreadable_version_skips_hint_and_logs_once(
        tmp_path,
        db_session_factory,
        monkeypatch,
        caplog,
        '__version__ = "1.0.0"\n__version__ = "2.0.0"\n',
    )


async def test_duplicate_identical_version_lines_are_accepted(
    tmp_path: Path,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version_file = tmp_path / "__init__.py"
    version_file.write_text(
        '__version__ = "9.9.9"\n__version__ = "9.9.9"\n', encoding="utf-8"
    )
    monkeypatch.setattr(mcp_server, "_VERSION_FILE", version_file)

    result = await _call_payment_due(tmp_path, db_session_factory, monkeypatch)

    assert len(result.content) == 2
    assert "9.9.9" in result.content[1].text
