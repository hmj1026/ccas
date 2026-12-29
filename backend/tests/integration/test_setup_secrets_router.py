"""Integration tests for /api/setup/secrets/* endpoints (oauth-onboarding-ui §5)."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from ccas.config import Settings, get_settings
from ccas.storage.models import BankConfig, BankSecret, BankSecretCandidate
from tests.conftest import build_test_settings
from tests.integration.conftest import auth_headers


@pytest.fixture
def brokers_config_path(tmp_path: Path) -> Path:
    """Isolated brokers.yaml path so tests never read repo config/brokers.yaml."""
    return tmp_path / "brokers.yaml"


@pytest.fixture
async def client(
    db_session: AsyncSession,
    secrets_env: Path,
    brokers_config_path: Path,
) -> AsyncGenerator[AsyncClient]:
    """FastAPI test client with isolated DB session and build_test_settings."""
    from ccas.api.app import create_app
    from ccas.storage.database import get_db_session

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    def _override_settings() -> Settings:
        pdf_passwords = {
            k.removeprefix("PDF_PASSWORD_"): v
            for k, v in os.environ.items()
            if k.startswith("PDF_PASSWORD_") and v
        }
        return build_test_settings(
            master_key_path=str(secrets_env),
            brokers_config_path=brokers_config_path,
            pdf_password_overrides=pdf_passwords,
        )

    app = create_app()
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_settings] = _override_settings
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://test") as ac:
        yield ac


def _write_brokers_yaml(
    path: Path,
    *,
    enabled: bool = False,
    sources: list[dict[str, object]],
) -> None:
    path.write_text(
        yaml.safe_dump(
            {"enabled": enabled, "lookback_days": 120, "sources": sources},
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def _make_broker_source(
    *,
    source_code: str = "SYNTH_SEC_MONTHLY",
    enabled: bool = False,
    broker_code: str = "SYNTH_SEC",
    broker_name: str = "合成證券",
    document_type: str = "monthly_statement",
    gmail_filter: str = "from:noreply@broker.example subject:對帳單",
    password_ref: str = "SYNTH_SEC",
    password_rule_hint: str = "合成提示規則",
) -> dict[str, object]:
    return {
        "source_code": source_code,
        "enabled": enabled,
        "broker_code": broker_code,
        "broker_name": broker_name,
        "document_type": document_type,
        "content": "pdf",
        "gmail_filter": gmail_filter,
        "password_ref": password_ref,
        "password_rule_hint": password_rule_hint,
        "parser": "text_export",
    }


@pytest.fixture
async def secrets_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncGenerator[Path]:
    """Isolated master.key path per test + clean Settings cache.

    Suppresses any ``PDF_PASSWORD_*`` value that may leak from the developer's
    repo-root ``.env``. We scan the live ``Settings._env_map`` to catch every
    such key (including ones added in future), then ``setenv("", "")`` so
    ``os.environ`` overrides the ``.env`` value with a falsy string — the
    production scanner treats falsy as absent.
    """
    master_key = tmp_path / "master.key"
    get_settings.cache_clear()
    monkeypatch.setenv("MASTER_KEY_PATH", str(master_key))
    leaked_keys = [k for k in get_settings()._env_map if k.startswith("PDF_PASSWORD_")]
    for key in leaked_keys:
        monkeypatch.setenv(key, "")
    get_settings.cache_clear()
    yield master_key
    get_settings.cache_clear()


def _make_config(code: str) -> BankConfig:
    return BankConfig(
        bank_code=code,
        bank_name=f"{code} Bank",
        gmail_filter=f"from:{code.lower()}@example.com",
    )


class TestListSecrets:
    async def test_lists_all_known_banks_with_none_source_when_empty(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
    ) -> None:
        db_session.add(_make_config("CTBC"))
        await db_session.commit()

        resp = await client.get("/api/setup/secrets", headers=auth_headers())

        assert resp.status_code == 200, resp.text
        items = resp.json()["data"]
        ctbc = next(i for i in items if i["bank_code"] == "CTBC")
        assert ctbc["has_db_secret"] is False
        assert ctbc["has_env_secret"] is False
        assert ctbc["effective_source"] == "none"

    async def test_env_only_marked_env(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add(_make_config("ESUN"))
        await db_session.commit()
        monkeypatch.setenv("PDF_PASSWORD_ESUN", "env-pw")
        get_settings.cache_clear()

        resp = await client.get("/api/setup/secrets", headers=auth_headers())
        item = next(i for i in resp.json()["data"] if i["bank_code"] == "ESUN")
        assert item["has_env_secret"] is True
        assert item["has_db_secret"] is False
        assert item["effective_source"] == "env"

    async def test_db_overrides_env_in_effective_source(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add(_make_config("CTBC"))
        monkeypatch.setenv("PDF_PASSWORD_CTBC", "env-pw")
        get_settings.cache_clear()
        settings = get_settings()
        cipher = settings.master_key_manager.encrypt("db-pw")
        db_session.add(BankSecret(bank_code="CTBC", encrypted_password=cipher))
        await db_session.commit()

        resp = await client.get("/api/setup/secrets", headers=auth_headers())
        item = next(i for i in resp.json()["data"] if i["bank_code"] == "CTBC")
        assert item["effective_source"] == "db"
        assert item["has_db_secret"] is True
        assert item["has_env_secret"] is True
        # CRITICAL: response must not leak plaintext or ciphertext.
        assert "env-pw" not in resp.text
        assert "db-pw" not in resp.text
        assert cipher not in resp.text

    async def test_requires_auth(self, client: AsyncClient) -> None:
        resp = await client.get("/api/setup/secrets")
        assert resp.status_code == 401


class TestUpsertSecret:
    async def test_creates_db_row_and_does_not_return_plaintext(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
    ) -> None:
        db_session.add(_make_config("CTBC"))
        await db_session.commit()

        resp = await client.put(
            "/api/setup/secrets/CTBC",
            json={"password": "super-secret-pw"},
            headers=auth_headers(),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["data"]["effective_source"] == "db"
        assert "super-secret-pw" not in resp.text

        row = await db_session.get(BankSecret, "CTBC")
        assert row is not None
        # Stored value must be encrypted, not plaintext.
        assert row.encrypted_password != "super-secret-pw"

    async def test_replaces_existing_row_on_repeat_put(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
    ) -> None:
        db_session.add(_make_config("CTBC"))
        await db_session.commit()

        await client.put(
            "/api/setup/secrets/CTBC",
            json={"password": "first"},
            headers=auth_headers(),
        )
        await client.put(
            "/api/setup/secrets/CTBC",
            json={"password": "second"},
            headers=auth_headers(),
        )

        # Decrypt and confirm second value won.
        settings = get_settings()
        row = await db_session.get(BankSecret, "CTBC")
        assert row is not None
        assert settings.master_key_manager.decrypt(row.encrypted_password) == "second"

    async def test_normalizes_code_to_upper(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
    ) -> None:
        db_session.add(_make_config("CTBC"))
        await db_session.commit()

        resp = await client.put(
            "/api/setup/secrets/ctbc",
            json={"password": "pw"},
            headers=auth_headers(),
        )

        assert resp.status_code == 200
        assert (await db_session.get(BankSecret, "CTBC")) is not None

    async def test_requires_auth(self, client: AsyncClient, secrets_env: Path) -> None:
        resp = await client.put("/api/setup/secrets/CTBC", json={"password": "pw"})
        assert resp.status_code == 401

    async def test_rejects_invalid_bank_code(
        self, client: AsyncClient, db_session: AsyncSession, secrets_env: Path
    ) -> None:
        """格式白名單：非 [A-Z0-9_-] 的 code 應回 422，不得寫入任意 Unicode。"""
        resp = await client.put(
            "/api/setup/secrets/CT.BC",
            json={"password": "pw"},
            headers=auth_headers(),
        )
        assert resp.status_code == 422
        # 不得有任何 BankSecret 列被寫入
        assert (await db_session.get(BankSecret, "CT.BC")) is None

    async def test_rejects_oversized_bank_code(
        self, client: AsyncClient, secrets_env: Path
    ) -> None:
        """超過 bank_code 欄位寬度（32）應回 422，不得靜默截斷。"""
        resp = await client.put(
            f"/api/setup/secrets/{'A' * 33}",
            json={"password": "pw"},
            headers=auth_headers(),
        )
        assert resp.status_code == 422


class TestDeleteSecret:
    async def test_deletes_existing_row(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
    ) -> None:
        settings = get_settings()
        cipher = settings.master_key_manager.encrypt("pw")
        db_session.add(_make_config("CTBC"))
        db_session.add(BankSecret(bank_code="CTBC", encrypted_password=cipher))
        await db_session.commit()

        resp = await client.delete("/api/setup/secrets/CTBC", headers=auth_headers())
        assert resp.status_code == 200, resp.text
        db_session.expire_all()
        assert (await db_session.get(BankSecret, "CTBC")) is None

    async def test_delete_missing_row_is_idempotent(
        self,
        client: AsyncClient,
        secrets_env: Path,
    ) -> None:
        resp = await client.delete("/api/setup/secrets/UNKNOWN", headers=auth_headers())
        assert resp.status_code == 200


class TestImportFromEnv:
    async def test_imports_env_secrets_skipping_existing_db_rows(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add_all([_make_config("CTBC"), _make_config("ESUN")])
        await db_session.commit()
        monkeypatch.setenv("PDF_PASSWORD_CTBC", "ctbc-env")
        monkeypatch.setenv("PDF_PASSWORD_ESUN", "esun-env")
        monkeypatch.setenv("PDF_PASSWORD_FOO_LEGACY_1", "should-be-ignored")
        get_settings.cache_clear()

        # Pre-populate one DB row to verify it is skipped.
        settings = get_settings()
        db_session.add(
            BankSecret(
                bank_code="ESUN",
                encrypted_password=settings.master_key_manager.encrypt("existing"),
            )
        )
        await db_session.commit()

        resp = await client.post(
            "/api/setup/secrets/import-from-env", headers=auth_headers()
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()["data"]
        assert body["imported"] == 1
        assert body["skipped_already_in_db"] == 1
        assert body["bank_codes_imported"] == ["CTBC"]

        # Decrypt to verify CTBC stored env value, ESUN preserved.
        ctbc_row = await db_session.get(BankSecret, "CTBC")
        esun_row = await db_session.get(BankSecret, "ESUN")
        assert ctbc_row is not None
        assert esun_row is not None
        assert (
            settings.master_key_manager.decrypt(ctbc_row.encrypted_password)
            == "ctbc-env"
        )
        assert (
            settings.master_key_manager.decrypt(esun_row.encrypted_password)
            == "existing"
        )

    async def test_idempotent_when_run_twice(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add(_make_config("CTBC"))
        await db_session.commit()
        monkeypatch.setenv("PDF_PASSWORD_CTBC", "pw")
        get_settings.cache_clear()

        first = await client.post(
            "/api/setup/secrets/import-from-env", headers=auth_headers()
        )
        second = await client.post(
            "/api/setup/secrets/import-from-env", headers=auth_headers()
        )
        assert first.json()["data"]["imported"] == 1
        assert second.json()["data"]["imported"] == 0
        assert second.json()["data"]["skipped_already_in_db"] == 1

    async def test_response_does_not_leak_passwords(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add(_make_config("CTBC"))
        await db_session.commit()
        monkeypatch.setenv("PDF_PASSWORD_CTBC", "topsecretpw")
        get_settings.cache_clear()

        resp = await client.post(
            "/api/setup/secrets/import-from-env", headers=auth_headers()
        )

        assert "topsecretpw" not in resp.text


class TestSecretCandidates:
    async def test_create_list_and_delete_candidates_without_leaking_secrets(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
    ) -> None:
        db_session.add(_make_config("SINOPAC"))
        await db_session.commit()

        create_resp = await client.post(
            "/api/setup/secrets/sinopac/candidates",
            json={"password": "broker-secret-value", "label": "證券對帳單"},
            headers=auth_headers(),
        )
        assert create_resp.status_code == 200, create_resp.text
        created = create_resp.json()["data"]
        assert created["label"] == "證券對帳單"
        assert "id" in created and "created_at" in created
        assert "broker-secret-value" not in create_resp.text
        assert "encrypted_password" not in create_resp.text

        row = await db_session.get(BankSecretCandidate, created["id"])
        assert row is not None
        assert row.bank_code == "SINOPAC"
        assert row.encrypted_password != "broker-secret-value"

        list_resp = await client.get("/api/setup/secrets", headers=auth_headers())
        assert list_resp.status_code == 200, list_resp.text
        item = next(i for i in list_resp.json()["data"] if i["bank_code"] == "SINOPAC")
        assert item["has_db_secret"] is False
        assert item["effective_source"] == "db"
        assert item["extra_candidates"] == [
            {
                "id": created["id"],
                "label": "證券對帳單",
                "created_at": created["created_at"],
            }
        ]
        assert "broker-secret-value" not in list_resp.text
        assert row.encrypted_password not in list_resp.text

        # Wrong bank code returns 404.
        wrong_bank = await client.delete(
            f"/api/setup/secrets/CTBC/candidates/{created['id']}",
            headers=auth_headers(),
        )
        assert wrong_bank.status_code == 404

        delete_resp = await client.delete(
            f"/api/setup/secrets/sinopac/candidates/{created['id']}",
            headers=auth_headers(),
        )
        assert delete_resp.status_code == 200, delete_resp.text
        assert delete_resp.json()["data"] == {
            "bank_code": "SINOPAC",
            "deleted_id": created["id"],
        }

        missing_resp = await client.delete(
            f"/api/setup/secrets/SINOPAC/candidates/{created['id']}",
            headers=auth_headers(),
        )
        assert missing_resp.status_code == 404

    async def test_rejects_invalid_bank_code_on_create_and_delete(
        self,
        client: AsyncClient,
        secrets_env: Path,
    ) -> None:
        create_resp = await client.post(
            "/api/setup/secrets/CT.BC/candidates",
            json={"password": "pw", "label": "bad"},
            headers=auth_headers(),
        )
        assert create_resp.status_code == 422

        delete_resp = await client.delete(
            "/api/setup/secrets/CT.BC/candidates/1",
            headers=auth_headers(),
        )
        assert delete_resp.status_code == 422

    async def test_delete_primary_keeps_db_effective_source_when_extra_exists(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
    ) -> None:
        db_session.add(_make_config("SINOPAC"))
        await db_session.commit()

        put_resp = await client.put(
            "/api/setup/secrets/SINOPAC",
            json={"password": "primary-password"},
            headers=auth_headers(),
        )
        assert put_resp.status_code == 200, put_resp.text
        cand_resp = await client.post(
            "/api/setup/secrets/SINOPAC/candidates",
            json={"password": "extra-password", "label": "證券"},
            headers=auth_headers(),
        )
        assert cand_resp.status_code == 200, cand_resp.text

        del_resp = await client.delete(
            "/api/setup/secrets/SINOPAC", headers=auth_headers()
        )
        assert del_resp.status_code == 200, del_resp.text
        assert del_resp.json()["data"] == {
            "bank_code": "SINOPAC",
            "effective_source": "db",
        }

        list_resp = await client.get("/api/setup/secrets", headers=auth_headers())
        assert list_resp.status_code == 200, list_resp.text
        item = next(i for i in list_resp.json()["data"] if i["bank_code"] == "SINOPAC")
        assert item["has_db_secret"] is False
        assert item["effective_source"] == "db"

    async def test_env_primary_with_extra_candidate_reports_env_and_no_primary_db(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_session.add(_make_config("ESUN"))
        await db_session.commit()
        monkeypatch.setenv("PDF_PASSWORD_ESUN", "env-secret-pw")
        get_settings.cache_clear()

        cand_resp = await client.post(
            "/api/setup/secrets/ESUN/candidates",
            json={"password": "extra-secret-pw", "label": "備用"},
            headers=auth_headers(),
        )
        assert cand_resp.status_code == 200, cand_resp.text

        list_resp = await client.get("/api/setup/secrets", headers=auth_headers())
        assert list_resp.status_code == 200, list_resp.text
        item = next(i for i in list_resp.json()["data"] if i["bank_code"] == "ESUN")
        assert item["has_env_secret"] is True
        assert item["has_db_secret"] is False
        assert item["effective_source"] == "db"


class TestBrokerSecrets:
    async def test_missing_brokers_config_keeps_list_unchanged_without_extra_warning(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        brokers_config_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        assert not brokers_config_path.exists()
        db_session.add(_make_config("CTBC"))
        await db_session.commit()

        with caplog.at_level(logging.WARNING):
            resp = await client.get("/api/setup/secrets", headers=auth_headers())

        assert resp.status_code == 200, resp.text
        items = resp.json()["data"]
        assert [i["bank_code"] for i in items] == ["CTBC"]
        assert items[0]["display_name"] is None
        assert items[0]["password_rule_hint"] is None
        router_warnings = [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING
            and r.name == "ccas.api.routers.setup.secrets"
        ]
        assert router_warnings == []

    async def test_disabled_global_and_source_still_listed_with_none_source(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        brokers_config_path: Path,
    ) -> None:
        _write_brokers_yaml(
            brokers_config_path,
            enabled=False,
            sources=[
                _make_broker_source(
                    source_code="SYNTH_SEC_MONTHLY",
                    enabled=False,
                    password_ref="SYNTH_SEC",
                    broker_name="合成證券",
                    gmail_filter="from:synth@broker.example subject:合成月對帳單",
                    password_rule_hint="測試規則提示",
                )
            ],
        )
        db_session.add(_make_config("CTBC"))
        await db_session.commit()

        resp = await client.get("/api/setup/secrets", headers=auth_headers())

        assert resp.status_code == 200, resp.text
        by_code = {i["bank_code"]: i for i in resp.json()["data"]}
        assert set(by_code) == {"CTBC", "SYNTH_SEC"}
        assert by_code["CTBC"]["display_name"] is None
        assert by_code["CTBC"]["password_rule_hint"] is None
        broker = by_code["SYNTH_SEC"]
        assert broker["has_db_secret"] is False
        assert broker["has_env_secret"] is False
        assert broker["effective_source"] == "none"
        assert broker["display_name"] == "合成證券"
        assert broker["password_rule_hint"] == "測試規則提示"
        assert "from:synth@broker.example" not in resp.text
        assert "gmail_filter" not in resp.text

    async def test_shared_password_ref_collapses_to_one_row_and_joins_distinct_values(
        self,
        client: AsyncClient,
        brokers_config_path: Path,
    ) -> None:
        _write_brokers_yaml(
            brokers_config_path,
            enabled=False,
            sources=[
                _make_broker_source(
                    source_code="SHARED_A",
                    broker_code="ALPHA_SEC",
                    broker_name="甲證券",
                    password_ref="SHARED_SEC",
                    password_rule_hint="規則一",
                ),
                _make_broker_source(
                    source_code="SHARED_B",
                    broker_code="BETA_SEC",
                    broker_name="乙證券",
                    password_ref="SHARED_SEC",
                    password_rule_hint="規則二",
                ),
                _make_broker_source(
                    source_code="SHARED_C",
                    broker_code="ALPHA_SEC",
                    broker_name="甲證券",
                    password_ref="SHARED_SEC",
                    password_rule_hint="規則一",
                ),
            ],
        )

        resp = await client.get("/api/setup/secrets", headers=auth_headers())

        assert resp.status_code == 200, resp.text
        items = resp.json()["data"]
        assert [i["bank_code"] for i in items] == ["SHARED_SEC"]
        assert items[0]["display_name"] == "甲證券、乙證券"
        assert items[0]["password_rule_hint"] == "規則一；規則二"

    async def test_conflicting_ref_with_inactive_bank_stays_plain_bank_row_and_warns(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        brokers_config_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        inactive_bank = _make_config("FUBON")
        inactive_bank.is_active = False
        db_session.add(inactive_bank)
        await db_session.commit()
        _write_brokers_yaml(
            brokers_config_path,
            enabled=False,
            sources=[
                _make_broker_source(
                    source_code="FUBON_SEC_MONTHLY",
                    broker_code="FUBON_SEC",
                    broker_name="富邦合成證券",
                    password_ref="FUBON",
                    password_rule_hint="不應顯示的提示",
                ),
                _make_broker_source(
                    source_code="OK_SEC_MONTHLY",
                    broker_code="OK_SEC",
                    broker_name="正常合成證券",
                    password_ref="OK_SEC",
                    password_rule_hint="正常提示",
                ),
            ],
        )

        with caplog.at_level(logging.WARNING):
            resp = await client.get("/api/setup/secrets", headers=auth_headers())

        assert resp.status_code == 200, resp.text
        by_code = {i["bank_code"]: i for i in resp.json()["data"]}
        assert by_code["FUBON"]["display_name"] is None
        assert by_code["FUBON"]["password_rule_hint"] is None
        assert by_code["OK_SEC"]["display_name"] == "正常合成證券"
        assert by_code["OK_SEC"]["password_rule_hint"] == "正常提示"
        warnings = [
            r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert any("FUBON" in msg for msg in warnings)

    async def test_invalid_brokers_config_returns_200_warns_and_keeps_stored_secrets(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        secrets_env: Path,
        brokers_config_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        settings = build_test_settings(
            master_key_path=str(secrets_env),
            brokers_config_path=brokers_config_path,
        )
        cipher = settings.master_key_manager.encrypt("stored-broker-pw")
        db_session.add(BankSecret(bank_code="STORED_SEC", encrypted_password=cipher))
        await db_session.commit()
        brokers_config_path.write_text(
            "enabled: true\nsources: [not_a_mapping\n", encoding="utf-8"
        )

        with caplog.at_level(logging.WARNING):
            resp = await client.get("/api/setup/secrets", headers=auth_headers())

        assert resp.status_code == 200, resp.text
        by_code = {i["bank_code"]: i for i in resp.json()["data"]}
        assert list(by_code) == ["STORED_SEC"]
        assert by_code["STORED_SEC"]["effective_source"] == "db"
        assert by_code["STORED_SEC"]["display_name"] is None
        assert by_code["STORED_SEC"]["password_rule_hint"] is None
        assert "stored-broker-pw" not in resp.text
        assert cipher not in resp.text
        warnings = [
            r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING
        ]
        assert any("brokers.yaml" in msg for msg in warnings)

    async def test_put_for_listed_broker_ref_works_end_to_end_without_leaking(
        self,
        client: AsyncClient,
        brokers_config_path: Path,
    ) -> None:
        _write_brokers_yaml(
            brokers_config_path,
            enabled=False,
            sources=[
                _make_broker_source(
                    source_code="ALPHA_SEC_MONTHLY",
                    broker_code="ALPHA_SEC",
                    broker_name="合成甲證券",
                    gmail_filter="from:alpha@broker.example subject:月對帳單",
                    password_ref="ALPHA_SEC",
                    password_rule_hint="規則提示",
                )
            ],
        )

        before = await client.get("/api/setup/secrets", headers=auth_headers())
        assert before.status_code == 200, before.text
        alpha_before = next(
            i for i in before.json()["data"] if i["bank_code"] == "ALPHA_SEC"
        )
        assert alpha_before["effective_source"] == "none"

        put_resp = await client.put(
            "/api/setup/secrets/ALPHA_SEC",
            json={"password": "synth-broker-password"},
            headers=auth_headers(),
        )
        assert put_resp.status_code == 200, put_resp.text
        assert "synth-broker-password" not in put_resp.text

        after = await client.get("/api/setup/secrets", headers=auth_headers())
        assert after.status_code == 200, after.text
        alpha_after = next(
            i for i in after.json()["data"] if i["bank_code"] == "ALPHA_SEC"
        )
        assert alpha_after["has_db_secret"] is True
        assert alpha_after["effective_source"] == "db"
        assert alpha_after["display_name"] == "合成甲證券"
        assert alpha_after["password_rule_hint"] == "規則提示"
        assert "synth-broker-password" not in after.text
        assert "from:alpha@broker.example" not in after.text
