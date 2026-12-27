"""MCP HTTP Settings defaults and loopback bind fail-closed.

Loopback enforcement belongs on ``create_http_app()``, not on Settings
validators: ``get_settings()`` is imported across workers and the REST API,
so a stray ``MCP_HTTP_HOST=0.0.0.0`` must not prevent those processes from
starting.
"""

from __future__ import annotations

import pytest

from ccas.config import Settings, get_settings

_DEFAULT_MCP_HTTP_HOST = "127.0.0.1"
_DEFAULT_MCP_HTTP_PORT = 8001
_ALL_INTERFACES_HOST = "0.0.0.0"
_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
_NON_LOOPBACK_HOSTS = ("0.0.0.0", "192.168.1.10", "::")


def _clear_mcp_http_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_HTTP_HOST", raising=False)
    monkeypatch.delenv("MCP_HTTP_PORT", raising=False)
    monkeypatch.delenv("MCP_OAUTH_ISSUER_URL", raising=False)


def test_mcp_http_settings_defaults_and_all_interfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_mcp_http_env(monkeypatch)
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    assert settings.mcp_http_host == _DEFAULT_MCP_HTTP_HOST
    assert settings.mcp_http_port == _DEFAULT_MCP_HTTP_PORT
    assert settings.mcp_oauth_issuer_url == ""

    monkeypatch.setenv("MCP_HTTP_HOST", _ALL_INTERFACES_HOST)
    get_settings.cache_clear()
    try:
        loaded = get_settings()
        assert loaded.mcp_http_host == _ALL_INTERFACES_HOST
    finally:
        get_settings.cache_clear()


def test_create_http_app_refuses_non_loopback_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ccas.mcp.http import create_http_app

    for host in _NON_LOOPBACK_HOSTS:
        monkeypatch.setenv("MCP_HTTP_HOST", host)
        get_settings.cache_clear()
        try:
            with pytest.raises(ValueError) as exc_info:
                create_http_app()
            message = str(exc_info.value)
            assert "loopback" in message.lower(), f"host={host!r}"
            assert repr(host) in message, f"host={host!r}"
        finally:
            get_settings.cache_clear()


def test_create_http_app_allows_loopback_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ccas.mcp.http import create_http_app

    for host in _LOOPBACK_HOSTS:
        monkeypatch.setenv("MCP_HTTP_HOST", host)
        get_settings.cache_clear()
        try:
            create_http_app()
        except ValueError as exc:
            pytest.fail(f"loopback host {host!r} must be accepted, got {exc}")
        finally:
            get_settings.cache_clear()


def test_create_http_app_ignores_deprecated_oauth_issuer_url(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ccas.mcp.http import create_http_app

    monkeypatch.setenv("MCP_HTTP_HOST", _DEFAULT_MCP_HTTP_HOST)
    for issuer in (
        "https://auth.example.com",
        "not-a-url",
        "password=issuer-secret",
    ):
        monkeypatch.setenv("MCP_OAUTH_ISSUER_URL", issuer)
        get_settings.cache_clear()
        try:
            create_http_app()
            captured = capsys.readouterr()
            assert captured.out == "", f"issuer={issuer!r}"
            assert "deprecated" in captured.err.lower(), f"issuer={issuer!r}"
            assert "ignored" in captured.err.lower(), f"issuer={issuer!r}"
            assert issuer not in captured.err, f"leaked issuer={issuer!r}"
        finally:
            get_settings.cache_clear()


async def test_audience_validation_tracks_the_token_verifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tie ``validate_token_resource`` to what the token verifier reports."""
    from pydantic import AnyHttpUrl, TypeAdapter

    import ccas.mcp.http as mcp_http

    monkeypatch.setattr(mcp_http, "is_valid_api_token", lambda _token: True)
    granted = await mcp_http._ApiTokenVerifier().verify_token("any-accepted-token")
    assert granted is not None

    if granted.resource is None:
        return

    resource_url = TypeAdapter(AnyHttpUrl).validate_python("http://127.0.0.1:8001/mcp")
    settings = mcp_http._auth_settings(resource_url, "https://auth.example.com")
    assert settings.validate_token_resource is True, (
        "the token verifier now reports an RFC 8707 resource indicator; "
        "_auth_settings must validate it instead of hardcoding False"
    )
