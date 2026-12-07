from pathlib import Path

from ccas.config import Settings


def test_ingestion_settings_factory_ignores_environment_and_env_file(
    ingestion_settings_factory, monkeypatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "API_TOKEN=dotenv-token\n"
        "INGEST_LOOKBACK_DAYS=17\n"
        "STAGING_DIR=dotenv-staging\n"
        "FUBON_NATIONAL_ID=dotenv-id\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(Settings.model_config, "env_file", env_file)
    monkeypatch.setenv("API_TOKEN", "environment-token")
    monkeypatch.setenv("INGEST_LOOKBACK_DAYS", "23")
    monkeypatch.setenv("STAGING_DIR", "environment-staging")
    monkeypatch.setenv("FUBON_NATIONAL_ID", "environment-id")

    settings = ingestion_settings_factory()
    overridden = ingestion_settings_factory(
        api_token="override-token",
        ingest_lookback_days=9,
        staging_dir=str(tmp_path / "staging"),
        gmail_credentials_path=str(tmp_path / "credentials.json"),
        gmail_token_path=str(tmp_path / "token.json"),
    )

    assert settings.api_token.get_secret_value() == "test-token"
    assert (
        settings.ingest_lookback_days
        == Settings.model_fields["ingest_lookback_days"].default
    )
    assert settings.staging_dir != "dotenv-staging"
    assert settings.staging_dir != "environment-staging"
    assert settings.get_bank_credential("FUBON", "NATIONAL_ID") is None

    assert overridden.api_token.get_secret_value() == "override-token"
    assert overridden.ingest_lookback_days == 9
    assert overridden.staging_dir == str((tmp_path / "staging").resolve())
    assert overridden.gmail_credentials_path == str(
        (tmp_path / "credentials.json").resolve()
    )
    assert overridden.gmail_token_path == str((tmp_path / "token.json").resolve())
