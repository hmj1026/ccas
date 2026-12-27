"""結構化日誌模組的單元測試。"""

import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from ccas.log import JsonFormatter, RedactingFilter, configure_logging


def _make_mock_settings(
    *,
    level: str = "INFO",
    fmt: str = "json",
    log_dir: str = "",
    log_file_max_bytes: int = 10_485_760,
    log_file_backup_count: int = 5,
    log_file_prefix: str = "ccas",
) -> object:
    """建立模擬 Settings 物件供 configure_logging 測試使用。"""
    from unittest.mock import MagicMock

    s = MagicMock()
    s.log_level = level
    s.log_format = fmt
    s.log_dir = log_dir
    s.log_file_max_bytes = log_file_max_bytes
    s.log_file_backup_count = log_file_backup_count
    s.log_file_prefix = log_file_prefix
    return s


def _make_record(
    msg: str,
    *,
    name: str = "test",
    level: int = logging.INFO,
    args: object = None,
    exc_info: object = None,
) -> logging.LogRecord:
    """建立測試用 LogRecord。"""
    return logging.LogRecord(
        name=name,
        level=level,
        pathname="",
        lineno=0,
        msg=msg,
        args=args,  # type: ignore[arg-type]
        exc_info=exc_info,  # type: ignore[arg-type]
    )


def _file_handlers() -> list[RotatingFileHandler]:
    return [
        h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)
    ]


def test_json_formatter_emits_required_fields_args_and_exception() -> None:
    """JsonFormatter 輸出合法 JSON，含必要欄位、展開 args 並附帶 exception。"""
    formatter = JsonFormatter()

    parsed = json.loads(
        formatter.format(
            _make_record("parse failed", name="ccas.parser.job", level=logging.WARNING)
        )
    )
    assert isinstance(parsed, dict)
    assert "timestamp" in parsed
    assert parsed["level"] == "WARNING"
    assert parsed["logger"] == "ccas.parser.job"
    assert parsed["message"] == "parse failed"

    parsed = json.loads(
        formatter.format(_make_record("processed %d items", args=(42,)))
    )
    assert parsed["message"] == "processed 42 items"

    try:
        raise ValueError("boom")
    except ValueError:
        exc_info = sys.exc_info()
    parsed = json.loads(
        formatter.format(
            _make_record("error occurred", level=logging.ERROR, exc_info=exc_info)
        )
    )
    assert "exception" in parsed
    assert "ValueError" in parsed["exception"]


# (訊息, 必須被遮罩的機敏值, 必須保留的片段)
_REDACTION_CASES: list[tuple[str, str, tuple[str, ...]]] = [
    # Anthropic SDK 例外可能不帶 api_key= 前綴；保留前綴、遮罩後綴
    (
        "anthropic API error: invalid key sk-ant-api03-abc_DEF-123xyz",
        "abc_DEF-123xyz",
        ("sk-ant-api03-",),
    ),
    ("Authorization: Bearer ya29.abc123xyz", "ya29.abc123xyz", ()),
    ("access_token=abc123secret", "abc123secret", ()),
    ('refresh_token: "rt_secret_value"', "rt_secret_value", ()),
    ("password=my_secret_pass", "my_secret_pass", ()),
    (
        "credentials_path=/home/user/.config/creds.json",
        "/home/user/.config/creds.json",
        (),
    ),
    ('national_id="A123456789"', "A123456789", ()),
    ("nid=B987654321", "B987654321", ()),
    ("roc_birthday=0881010", "0881010", ()),
    ('card_last4="1234"', 'card_last4="1234"', ()),
    ("chat_id=123456789", "123456789", ()),
    ('telegram_chat_id: "-1001234567890"', "1001234567890", ()),
    ('jwt="eyJhbGciOi.eyJzdWIiOi.SflKxwRJSM"', "SflKxwRJSM", ()),
    # FUBON 在 Authorization 使用無 Bearer 前綴的原始 JWT
    ("Authorization=eyJhbGciOi.eyJzdWIiOi.SflKxwRJSM", "SflKxwRJSM", ()),
    (
        "request headers: Cookie: ccas_session=1.1781102450.deadbeefcafe",
        "deadbeefcafe",
        ("ccas_session=",),
    ),
    (
        "Set-Cookie: ccas_session=1.1781102450.deadbeefcafe;"
        " HttpOnly; Path=/; SameSite=lax",
        "deadbeefcafe",
        ("HttpOnly", "SameSite=lax"),
    ),
    # 結構式 fallback：cookie 名稱被覆寫時 token 仍須遮罩
    (
        "Cookie: my_custom_session=3.1781102450." + "a1" * 32,
        "3.1781102450." + "a1" * 32,
        (),
    ),
    # 銀行後綴環境變數名稱：保留 key、遮罩值
    (
        "env dump: PDF_PASSWORD_CTBC=secret-pass-123",
        "secret-pass-123",
        ("PDF_PASSWORD_CTBC",),
    ),
    ("pdf_password_esun = TopSecret!9", "TopSecret!9", ()),
]


def test_redacting_filter_masks_secret_and_pii_patterns() -> None:
    """每種機敏/PII 樣式皆被遮罩，且指定的除錯片段保留。"""
    filt = RedactingFilter()
    for msg, secret, kept in _REDACTION_CASES:
        record = _make_record(msg)
        assert filt.filter(record) is True
        assert "[REDACTED]" in record.msg, msg
        assert secret not in record.msg, msg
        for fragment in kept:
            assert fragment in record.msg, (msg, fragment)

    normal = _make_record("Processed 5 bills successfully")
    assert filt.filter(normal) is True
    assert normal.msg == "Processed 5 bills successfully"


def test_redacting_filter_masks_tuple_and_dict_args() -> None:
    """tuple 與 dict 形式的 args 皆被遮罩。"""
    filt = RedactingFilter()

    rec_tuple = _make_record("token is %s", args=("bearer abc123",))
    filt.filter(rec_tuple)
    assert isinstance(rec_tuple.args, tuple)
    assert rec_tuple.args[0] == "bearer [REDACTED]"

    for value, secret in [
        ("password=secret123", "secret123"),
        ("national_id=A123456789", "A123456789"),
    ]:
        rec_dict = _make_record("%(key)s")
        rec_dict.args = {"key": value}
        filt.filter(rec_dict)
        assert isinstance(rec_dict.args, dict)
        assert "[REDACTED]" in rec_dict.args["key"], value
        assert secret not in rec_dict.args["key"], value


def test_redacts_telegram_bot_url_in_msg_exception_args_and_tracebacks() -> None:
    """P0-1: Telegram bot token in URLs must be redacted across msg,
    Exception args (without breaking numeric args), and formatted tracebacks."""
    filt = RedactingFilter()
    secret = "123456789:AAH_secret-Token_99"
    url = f"https://api.telegram.org/bot{secret}/sendMessage"

    # 1. Message + Exception tuple/dict args + numeric args preserved
    exc = RuntimeError(f"POST {url} failed")
    rec_tuple = _make_record("err %d: %s", args=(500, exc))
    filt.filter(rec_tuple)
    formatted = rec_tuple.getMessage()
    assert "err 500:" in formatted
    assert secret not in formatted
    assert "/bot[REDACTED]/sendMessage" in formatted

    rec_dict = _make_record("err: %(e)s")
    rec_dict.args = {"e": exc}
    filt.filter(rec_dict)
    assert secret not in rec_dict.getMessage()
    assert "/bot[REDACTED]/sendMessage" in rec_dict.getMessage()

    # 2. JsonFormatter + text formatter tracebacks
    try:
        raise RuntimeError(f"Client error for url '{url}'")
    except RuntimeError:
        exc_info = sys.exc_info()

    rec_exc = _make_record("failed", level=logging.ERROR, exc_info=exc_info)
    json_out = json.loads(JsonFormatter().format(rec_exc))
    assert secret not in json_out["exception"]
    assert "/bot[REDACTED]/sendMessage" in json_out["exception"]

    configure_logging(_make_mock_settings(fmt="text"))  # type: ignore[arg-type]
    text_formatter = logging.getLogger().handlers[0].formatter
    assert text_formatter is not None
    text_out = text_formatter.format(rec_exc)
    assert secret not in text_out
    assert "/bot[REDACTED]/sendMessage" in text_out


def test_configure_logging_stream_handler_level_formatter_and_idempotence() -> None:
    """未設 log_dir 時僅一個 StreamHandler；level/formatter/filter 正確且冪等。"""
    configure_logging(_make_mock_settings(level="DEBUG"))  # type: ignore[arg-type]
    root = logging.getLogger()
    assert root.level == logging.DEBUG

    s = _make_mock_settings()
    configure_logging(s)  # type: ignore[arg-type]
    configure_logging(s)  # type: ignore[arg-type]
    assert len(root.handlers) == 1
    handler = root.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    assert not isinstance(handler, RotatingFileHandler)
    assert isinstance(handler.formatter, JsonFormatter)
    assert RedactingFilter in [type(f) for f in handler.filters]

    configure_logging(_make_mock_settings(fmt="text"))  # type: ignore[arg-type]
    assert len(root.handlers) == 1
    assert not isinstance(root.handlers[0].formatter, JsonFormatter)


def test_file_handler_configuration(tmp_path: Path) -> None:
    """設定 log_dir 時建立 RotatingFileHandler 並驗證參數、目錄、filter 與冪等。"""
    new_dir = tmp_path / "nested" / "logs"
    assert not new_dir.exists()
    s = _make_mock_settings(
        log_dir=str(new_dir),
        log_file_max_bytes=5_000_000,
        log_file_backup_count=3,
        log_file_prefix="ccas-worker",
    )
    configure_logging(s)  # type: ignore[arg-type]
    configure_logging(s)  # type: ignore[arg-type]

    assert new_dir.exists()
    file_handlers = _file_handlers()
    assert len(file_handlers) == 1
    fh = file_handlers[0]
    assert fh.maxBytes == 5_000_000
    assert fh.backupCount == 3
    assert fh.baseFilename.endswith("ccas-worker.log")
    assert RedactingFilter in [type(f) for f in fh.filters]
    assert isinstance(fh.formatter, JsonFormatter)

    configure_logging(
        _make_mock_settings(log_dir=str(tmp_path), fmt="text")  # type: ignore[arg-type]
    )
    file_handlers = _file_handlers()
    assert len(file_handlers) == 1
    assert not isinstance(file_handlers[0].formatter, JsonFormatter)
