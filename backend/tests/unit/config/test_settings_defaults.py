"""Verify Settings defaults match user-guide §2 documented values."""

import pytest
from pydantic import ValidationError

from ccas.config import Settings


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    """以最小必要環境建立 Settings；``env`` 覆寫額外環境變數。"""
    monkeypatch.setenv("API_TOKEN", "test-token")
    for name in (
        "INGEST_LOOKBACK_DAYS",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_ALLOWED_CHAT_IDS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)


def test_documented_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """每個欄位對應 user-guide §2 選填環境變數表的一列。"""
    settings = _settings(monkeypatch)

    assert "sqlite+aiosqlite:///" in settings.database_url
    assert settings.database_url.endswith("data/ccas.db")
    origins = settings.get_frontend_origins()
    assert "http://127.0.0.1:5173" in origins
    assert "http://localhost:5173" in origins
    assert settings.fubon_manual_staging_dir.endswith("manual-staging/FUBON")

    expected = {
        "api_host": "0.0.0.0",
        "api_port": 8000,
        "redis_url": "redis://localhost:6379/0",
        "log_level": "INFO",
        "log_format": "json",
        "api_session_cookie_name": "ccas_session",
        "api_session_max_age": 43200,
        # Secure-by-default: cookie only sent over TLS unless explicitly opted out.
        "api_cookie_secure": True,
        "fubon_captcha_max_retries": 7,
        "fubon_captcha_fallback_llm": False,
        "ingest_lookback_days": 120,
        "telegram_chat_id": "",
        "telegram_allowed_chat_ids": "",
    }
    for field, value in expected.items():
        assert getattr(settings, field) == value, field
    assert settings.telegram_bot_token.get_secret_value() == ""


def test_env_overrides_and_field_name_init(monkeypatch: pytest.MonkeyPatch) -> None:
    """可透過環境變數 opt-out / 設零，且可用欄位名稱初始化。"""
    # HTTP-only local dev can opt out via API_COOKIE_SECURE=false.
    assert _settings(monkeypatch, API_COOKIE_SECURE="false").api_cookie_secure is False
    assert _settings(monkeypatch, INGEST_LOOKBACK_DAYS="0").ingest_lookback_days == 0

    monkeypatch.delenv("INGEST_LOOKBACK_DAYS", raising=False)
    assert Settings(_env_file=None, ingest_lookback_days=3).ingest_lookback_days == 3


def test_required_and_invalid_fields_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺 API_TOKEN、負 lookback 或非數字 chat id 皆拒收並指名設定。"""
    monkeypatch.delenv("API_TOKEN", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)

    for env_name, value in [
        ("INGEST_LOOKBACK_DAYS", "-1"),
        ("TELEGRAM_CHAT_ID", "not-a-chat-id"),
    ]:
        with pytest.raises(ValidationError, match=env_name):
            _settings(monkeypatch, **{env_name: value})


def test_telegram_chat_id_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    """TELEGRAM_CHAT_ID 非空時必須可解析為 int（負數群組 ID 合法），空白被去除。"""
    for raw, expected in [
        ("12345", "12345"),
        ("-12345", "-12345"),
        ("  12345  ", "12345"),
        ("   ", ""),
    ]:
        assert (
            _settings(monkeypatch, TELEGRAM_CHAT_ID=raw).telegram_chat_id == expected
        ), raw
