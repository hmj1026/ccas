"""The backend image takes root files from the root, never from a second copy.

``backend/docker-image/`` used to hold committed copies of ``.env.example``, the
entrypoint and the config templates. Commits ``19eda1c`` and ``5b7104d`` only
repaired a copy that a change to the root file had left behind. The Dockerfile now
reads the root files through the named build context ``ccas-repo-root``.
"""

import re
import subprocess
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[4]
_CONTEXT = "ccas-repo-root"


def _root_sources(dockerfile: str) -> list[str]:
    """Return every path the Dockerfile copies from the root build context."""
    sources: list[str] = []
    for line in dockerfile.replace("\\\n", " ").splitlines():
        if re.match(rf"COPY\s.*--from={_CONTEXT}\s", line):
            args = [part for part in line.split()[1:] if not part.startswith("--")]
            sources.extend(args[:-1])
    return sources


def test_image_files_exist_at_the_repository_root() -> None:
    sources = _root_sources((_REPO_ROOT / "backend/Dockerfile").read_text())

    assert set(sources) == {
        ".env.example",
        "config/*.example.yaml",
        "scripts/check-env.sh",
        "scripts/docker-entrypoint.sh",
    }
    missing = [source for source in sources if not list(_REPO_ROOT.glob(source))]
    assert missing == []


def test_every_backend_build_passes_the_root_context() -> None:
    compose = yaml.safe_load((_REPO_ROOT / "docker-compose.yaml").read_text())
    without = [
        name
        for name, service in compose["services"].items()
        if (build := service.get("build"))
        and build["context"] == "./backend"
        and build.get("additional_contexts") != {_CONTEXT: "."}
    ]
    assert without == [], f"use `build: *backend-build` in: {without}"

    release = yaml.safe_load(
        (_REPO_ROOT / ".github/workflows/release-docker.yaml").read_text()
    )
    job = release["jobs"]["build-and-push"]
    images = {row["image"]: row for row in job["strategy"]["matrix"]["include"]}
    assert images["ccas-backend"]["build_contexts"] == f"{_CONTEXT}=."
    build_step = next(
        step for step in job["steps"] if step.get("name") == "Build and push"
    )
    assert build_step["with"]["build-contexts"] == "${{ matrix.build_contexts }}"


def test_backend_holds_no_copy_of_a_root_file_used_by_the_image() -> None:
    tracked = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-files", "backend"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    names = {
        path.name
        for source in _root_sources((_REPO_ROOT / "backend/Dockerfile").read_text())
        for path in _REPO_ROOT.glob(source)
    }
    copies = [path for path in tracked if Path(path).name in names]
    assert copies == [], (
        "Edit the file at the repository root and read it in backend/Dockerfile with "
        f"`COPY --from={_CONTEXT}`; delete the copies: {copies}"
    )
