"""Broker source configuration and safe diagnostics."""

import logging
import traceback
from pathlib import Path

import pytest
import yaml

from ccas import config as app_config
from ccas.investments.config import (
    BrokersConfigError,
    load_brokers_config,
    resolve_brokers_config_path,
)
from tests.conftest import build_test_settings

ROOT = Path(__file__).resolve().parents[4]
SOURCE = dict(
    source_code="yuanta_sec_monthly",
    broker_code="yuanta_sec",
    broker_name="元大證券",
    document_type="monthly_statement",
    content="pdf",
    gmail_filter="from:sender subject:月對帳單",
    password_ref="yuanta_sec",
    password_rule_hint="身分證字號",
    parser="text_export",
    enabled=True,
)


def test_path_precedence_and_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BANK_CONFIG_DIR", raising=False)
    default = build_test_settings()
    assert (
        resolve_brokers_config_path(default)
        == app_config._APP_ROOT.parent / "config/brokers.yaml"
    )
    monkeypatch.setenv("BANK_CONFIG_DIR", str(tmp_path))
    assert resolve_brokers_config_path(default) == tmp_path / "brokers.yaml"
    caplog.set_level(logging.WARNING)
    assert not load_brokers_config(default).enabled
    assert not caplog.records
    settings = build_test_settings(brokers_config_path=tmp_path / "custom.yaml")
    assert resolve_brokers_config_path(settings) == tmp_path / "custom.yaml"
    config = load_brokers_config(settings)
    assert not config.enabled and not config.sources
    assert caplog.messages == [
        "BROKERS_CONFIG_PATH file missing, broker collection disabled"
    ]
    assert caplog.records[0].levelno == logging.WARNING


def test_example_disabled() -> None:
    config = load_brokers_config(
        build_test_settings(brokers_config_path=ROOT / "config/brokers.example.yaml")
    )
    assert not config.enabled and len(config.sources) == 7
    assert all(
        not source.enabled and "<" in source.gmail_filter for source in config.sources
    )
    daily = next(s for s in config.sources if s.source_code == "FUBON_SEC_SUB_DAILY")
    assert daily.document_type == "sub_brokerage_daily"
    assert daily.gmail_filter == "from:<富邦證券對帳單寄件者> subject:複委託日對帳單"
    monthly = next(s for s in config.sources if s.source_code == "CATHAY_SEC_MONTHLY")
    assert monthly.gmail_filter.endswith(" subject:國泰綜合證券月對帳單")
    assert {source.password_ref for source in config.sources} == {
        "YUANTA_SEC",
        "SINOPAC_SEC",
        "CATHAY_SEC",
        "FUBON_SEC",
    }


def test_normalized_codes_and_lookback(tmp_path: Path) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text(
        yaml.safe_dump({"enabled": True, "sources": [dict(SOURCE, lookback_days=0)]})
    )
    config = load_brokers_config(build_test_settings(brokers_config_path=path))
    (source,) = config.sources
    assert config.enabled and source.enabled
    assert source.source_code == "YUANTA_SEC_MONTHLY"
    assert source.broker_code == source.password_ref == "YUANTA_SEC"
    assert config.lookback_days == 120 and source.lookback_days == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("gmail_filter", "from:<sender> subject:x"),
        ("gmail_filter", "subject:x"),
        ("gmail_filter", "from:sender"),
        ("gmail_filter", "from: subject:x"),
        ("gmail_filter", "notfrom:x subject:x"),
        ("gmail_filter", "from:x OR subject:y"),
        ("gmail_filter", "from:x subject:y OR is:unread"),
        ("gmail_filter", "-from:x subject:y"),
        ("gmail_filter", "from:x -subject:y"),
        ("gmail_filter", 'from:"" subject:y'),
        ("gmail_filter", 'from:x subject:""'),
        ("gmail_filter", "from:() subject:y"),
        ("gmail_filter", "from:x subject:()"),
        ("gmail_filter", 'from:x "text subject:y"'),
        ("gmail_filter", "from:x subject:(-y)"),
        ("gmail_filter", "from:(a OR -b) subject:c"),
        ("gmail_filter", "from:{a -b} subject:c"),
        ("gmail_filter", "from:(OR) subject:c"),
        ("gmail_filter", 'from:(a OR "") subject:c'),
        ("gmail_filter", 'from:a subject:{c " "}'),
        ("gmail_filter", "from:a subject:(c OR)"),
        ("gmail_filter", "from:a subject:c {x y}"),
        ("password_rule_hint", "4111-1111 1111-1111"),
        ("password_rule_hint", "Token: private-value"),
        ("password_rule_hint", "字號 A123456789"),
        ("password_rule_hint", "password=private-value"),
        ("password_rule_hint", "4111111111111111"),
        ("lookback_days", -1),
        ("password_ref", "bad/ref"),
        ("broker_code", "bad/code"),
        ("source_code", "x" * 33),
        ("parser", "other"),
        ("content", "body"),
        ("document_type", "other"),
    ],
)
def test_invalid_source(tmp_path: Path, field: str, value: object) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text(yaml.safe_dump({"sources": [{**SOURCE, field: value}]}))
    with pytest.raises(BrokersConfigError) as caught:
        load_brokers_config(build_test_settings(brokers_config_path=path))
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    if field == "gmail_filter":
        assert "from:(a OR b)" in str(error)
    assert "sources[0]" in str(error) and field in str(error)
    if field == "password_rule_hint":
        assert "YUANTA_SEC_MONTHLY" in str(error)
        assert str(value) not in str(error) + repr(error) + "".join(
            traceback.format_exception(error)
        )


def test_duplicate_after_normalization(tmp_path: Path) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text(
        yaml.safe_dump(
            {"sources": [SOURCE, dict(SOURCE, source_code="YUANTA_SEC_MONTHLY")]}
        )
    )
    with pytest.raises(BrokersConfigError, match=r"sources\[1\].*source_code"):
        load_brokers_config(build_test_settings(brokers_config_path=path))


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "unknown: true",
        "lookback_days: -1",
        "sources: [",
        "sources:\n  - password_rule_hint: [A123456789",
    ],
)
def test_invalid_config_never_falls_back_or_exposes_yaml(
    tmp_path: Path, raw: str
) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text(raw)
    with pytest.raises(BrokersConfigError) as caught:
        load_brokers_config(build_test_settings(brokers_config_path=path))
    assert "A123456789" not in "".join(traceback.format_exception(caught.value))


def test_duplicate_yaml_key_cannot_override_opt_out(tmp_path: Path) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text("enabled: false\nenabled: true\n")
    with pytest.raises(BrokersConfigError) as caught:
        load_brokers_config(build_test_settings(brokers_config_path=path))
    assert str(caught.value) == "brokers.yaml: invalid YAML at line 1, column 1"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_invalid_yaml_reports_only_position(tmp_path: Path) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text("sources:\n  [secret")
    with pytest.raises(BrokersConfigError) as caught:
        load_brokers_config(build_test_settings(brokers_config_path=path))
    assert str(caught.value) == "brokers.yaml: invalid YAML at line 2, column 10"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize("raw", ["", "[]", "sources: [false]"])
def test_invalid_configuration_shape(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text(raw)
    with pytest.raises(BrokersConfigError, match=" configuration:") as caught:
        load_brokers_config(build_test_settings(brokers_config_path=path))
    assert "unknown field" not in str(caught.value)


@pytest.mark.parametrize("query", ["from:(a OR b) subject:c", "FROM:{a b} SuBJeCt:c"])
def test_multiple_senders(tmp_path: Path, query: str) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text(yaml.safe_dump({"sources": [dict(SOURCE, gmail_filter=query)]}))
    config = load_brokers_config(build_test_settings(brokers_config_path=path))
    assert config.sources[0].gmail_filter == query


@pytest.mark.parametrize(
    "tag", ["!!bool SECRETVALUE", "!!timestamp x", "!!timestamp {=: x}", "!!int ''"]
)
def test_invalid_yaml_tag_is_redacted(tmp_path: Path, tag: str) -> None:
    path = tmp_path / "brokers.yaml"
    path.write_text(f"enabled: {tag}")
    with pytest.raises(BrokersConfigError) as caught:
        load_brokers_config(build_test_settings(brokers_config_path=path))
    error = caught.value
    assert str(error) == "brokers.yaml: invalid YAML"
    assert error.__cause__ is None and error.__context__ is None
    assert tag.split()[1] not in str(error)


@pytest.mark.parametrize("key", ["19900101", "hunterpass"])
@pytest.mark.parametrize("nested", [False, True])
def test_unknown_field_is_redacted(tmp_path: Path, key: str, nested: bool) -> None:
    path = tmp_path / "brokers.yaml"
    data = {key: True}
    if nested:
        data = {"sources": [{**SOURCE, "source_code": "A123456789", key: True}]}
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(BrokersConfigError, match="unknown field") as caught:
        load_brokers_config(build_test_settings(brokers_config_path=path))
    assert key not in str(caught.value)
    assert "A123456789" not in str(caught.value)


@pytest.mark.parametrize("subject", ['"月 對帳單"', '"monthly OR daily"'])
def test_quoted_subject(tmp_path: Path, subject: str) -> None:
    path = tmp_path / "brokers.yaml"
    query = f"from:sender subject:{subject}"
    path.write_text(yaml.safe_dump({"sources": [dict(SOURCE, gmail_filter=query)]}))
    config = load_brokers_config(build_test_settings(brokers_config_path=path))
    assert config.sources[0].gmail_filter == query
