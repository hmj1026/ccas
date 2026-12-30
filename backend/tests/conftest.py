"""Fixtures shared by the unit, integration, and e2e test suites."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ccas.config import Settings
from ccas.pipeline import run_lock
from ccas.storage.models import Base
from tests import checkout_guard, redis_guard, write_guard

checkout_guard.install()
redis_guard.install()
write_guard.install()


@pytest.fixture(autouse=True)
def _no_unguarded_writes() -> Iterator[None]:
    with write_guard.fail_on_unguarded_writes():
        yield


@pytest.fixture(autouse=True)
def _no_checkout_access() -> Iterator[None]:
    with checkout_guard.fail_on_checkout_access():
        yield


@pytest.fixture(autouse=True)
def _isolated_pipeline_lock(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Give every test its own pipeline lock file, created only when used."""
    built: list[Settings] = []

    def _settings() -> Settings:
        if not built:
            root = tmp_path_factory.mktemp("pipeline-lock")
            built.append(
                build_test_settings(database_url=f"sqlite+aiosqlite:///{root}/ccas.db")
            )
        return built[0]

    monkeypatch.setattr(run_lock, "get_settings", _settings)


@pytest.fixture
async def pipeline_lease(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[run_lock.PipelineRunLease]:
    """A real lease, for tests that call ``run_pipeline`` directly."""
    path = tmp_path_factory.mktemp("pipeline-lease") / "lease.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine)
    async with run_lock.hold_pipeline_lock(factory, wait_seconds=0) as lease:
        yield lease
    await engine.dispose()


@pytest.fixture(autouse=True)
def _pin_ocr_unavailable(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin OCR availability to the CI default (no tesseract).

    ``is_ocr_available()`` probes the host PATH, so unpatched tests would take a
    different code path on a developer machine than in CI; mark tests that
    exercise the probe itself with ``real_ocr_probe`` to opt out. A test opting
    into the OCR path must also patch the functions that run tesseract
    (``extract_text_from_image``, and ``_ocr_page_full`` in ``ctbc_v1``),
    because pinning availability to ``True`` alone still reaches the host
    binary.
    """
    if request.node.get_closest_marker("real_ocr_probe") is not None:
        return
    monkeypatch.setattr("ccas.parser.ocr.is_ocr_available", lambda: False, raising=True)
    monkeypatch.setattr(
        "ccas.parser.banks.ctbc_v1.is_ocr_available", lambda: False, raising=True
    )


@pytest.fixture(autouse=True)
def _run_isolated_in_thread(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run isolated PDF work in a thread, so tests can use local fakes and patches.

    A child process cannot see monkeypatches or classes defined inside a test.
    Mark a test ``real_isolation`` to run the real child.
    """
    if request.node.get_closest_marker("real_isolation") is not None:
        return
    monkeypatch.setattr("ccas.decryptor.decrypt.run_isolated", asyncio.to_thread)
    monkeypatch.setattr("ccas.parser.intake.run_isolated", asyncio.to_thread)
    monkeypatch.setattr("ccas.investments.collector.run_isolated", asyncio.to_thread)


def build_test_settings(
    *,
    bank_credential_overrides: Mapping[tuple[str, str], str] | None = None,
    pdf_password_overrides: Mapping[str, str] | None = None,
    **overrides: Any,
) -> Settings:
    """Build real ``Settings`` independently of dotenv and host env.

    ``bank_credential_overrides`` populates ``{BANK}_{KEY}`` login-credential
    entries and ``pdf_password_overrides`` populates ``PDF_PASSWORD_{BANK}``
    entries without touching the process environment.
    """
    values = {"api_token": "test-token", **overrides}
    env: dict[str, str] = {
        f"{bank_code}_{key}".upper(): value
        for (bank_code, key), value in (bank_credential_overrides or {}).items()
    }
    for bank_code, password in (pdf_password_overrides or {}).items():
        env[f"PDF_PASSWORD_{bank_code.upper()}"] = password
    with patch.dict(os.environ, env, clear=True):
        return Settings(_env_file=None, **values)


@pytest.fixture
def ingestion_settings_factory() -> Callable[..., Settings]:
    """Fixture wrapper around :func:`build_test_settings`."""
    return build_test_settings
