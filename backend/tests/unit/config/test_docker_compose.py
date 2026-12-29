"""Verify docker-compose.yaml matches user-guide §6 service definitions.

Parses YAML only — does not start containers.
"""

from pathlib import Path

import pytest
import yaml

_COMPOSE_PATH = Path(__file__).resolve().parents[4] / "docker-compose.yaml"
_REPO_ROOT = Path(__file__).resolve().parents[4]

EXPECTED_SERVICES = {"backend", "worker", "scheduler", "bot", "frontend", "redis"}


@pytest.fixture(scope="module")
def compose():
    if not _COMPOSE_PATH.exists():
        pytest.skip(f"docker-compose.yaml not found at {_COMPOSE_PATH}")
    return yaml.safe_load(_COMPOSE_PATH.read_text())


class TestDockerComposeServices:
    def test_all_six_services_defined(self, compose):
        actual = set(compose["services"]) & EXPECTED_SERVICES
        assert actual == EXPECTED_SERVICES

    def test_backend_port_8000(self, compose):
        ports = compose["services"]["backend"]["ports"]
        assert any("8000" in p for p in ports)

    def test_frontend_port_8080(self, compose):
        ports = compose["services"]["frontend"]["ports"]
        assert any("8080" in p for p in ports)

    def test_redis_port_6379(self, compose):
        ports = compose["services"]["redis"]["ports"]
        assert any("6379" in p for p in ports)

    def test_backend_healthcheck_defined(self, compose):
        assert "healthcheck" in compose["services"]["backend"]

    def test_backend_target_production(self, compose):
        assert compose["services"]["backend"]["build"]["target"] == "production"

    def test_frontend_target_production(self, compose):
        assert compose["services"]["frontend"]["build"]["target"] == "production"


@pytest.mark.parametrize("name", ["docker-compose.yaml", "docker/docker-compose.yml"])
def test_python_services_reap_orphaned_processes(name: str) -> None:
    """A killed PDF parse leaves orphans that only an init process reaps (#328)."""
    services = yaml.safe_load((_REPO_ROOT / name).read_text())["services"]
    for service in ("backend", "worker", "scheduler", "bot"):
        assert services[service].get("init") is True, service


def test_statement_pdf_migration_runs_in_both_docker_entrypoints() -> None:
    source_entrypoint = (_REPO_ROOT / "scripts/docker-entrypoint.sh").read_text()
    image_entrypoint = (
        _REPO_ROOT / "backend/docker-image/scripts/docker-entrypoint.sh"
    ).read_text()

    assert source_entrypoint == image_entrypoint
    assert "uv run python -m ccas.tools.encrypt_statement_pdfs" in source_entrypoint
    assert "conversion_status=$?" in source_entrypoint
    assert '"${conversion_status}" -eq 3' in source_entrypoint
    assert '"${conversion_status}" -eq 4' in source_entrypoint
    assert '"${conversion_status}" -eq 5' in source_entrypoint
    assert '"${conversion_status}" -eq 2' not in source_entrypoint
    assert (
        "Some staged PDFs were skipped as unrecognised or corrupt: %s"
        in source_entrypoint
    )
    assert "line#unrecognized: " in source_entrypoint
    assert "legacy plaintext statement PDFs were left unencrypted" in source_entrypoint
    assert "--accept-current-key" in source_entrypoint
    assert "converter itself failed to run" in source_entrypoint
