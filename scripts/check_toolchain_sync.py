#!/usr/bin/env python3
"""Verify Python, Node, pnpm, and uv versions stay aligned across config, Docker, and CI.

SSOT per toolchain:
- Python X.Y: ``backend/pyproject.toml`` (``[project].requires-python``)
- pnpm X.Y.Z: ``frontend/package.json`` (``packageManager``)
- Node major N: ``frontend/Dockerfile`` (``FROM node:N-slim``)
- uv X.Y: ``backend/Dockerfile`` (``FROM ghcr.io/astral-sh/uv:X.Y``)
"""

import argparse
import json
from pathlib import Path
import re
import sys
import tomllib

_PY_REQ_RE = re.compile(r">=\s*(\d+\.\d+)")
_PY_DOCKER_RE = re.compile(r"^\s*FROM\s+python:(\d+\.\d+)(?:-[^\s]+)?\b", re.MULTILINE)
_PY_CI_RE = re.compile(r'^\s*python-version:\s*["\']?(\d+\.\d+)["\']?\s*$', re.MULTILINE)

_PNPM_PM_RE = re.compile(r"^pnpm@(\d+\.\d+\.\d+)(?:\+.+)?$")
_PNPM_DOCKER_RE = re.compile(r"\bpnpm@(\d+\.\d+\.\d+)\b")
_PNPM_CI_RE = re.compile(
    r"uses:\s*pnpm/action-setup@[^\n]+\n(?:\s+with:\s*\n)?(?:\s+[a-z_-]+:[^\n]+\n)*?\s+version:\s*[\"']?([^\"'\s]+)[\"']?",
    re.MULTILINE,
)

_NODE_DOCKER_RE = re.compile(r"^\s*FROM\s+node:(\d+)(?:-[^\s]+)?\b", re.MULTILINE)
_NODE_CI_RE = re.compile(r'^\s*node-version:\s*["\']?(\d+)["\']?\s*$', re.MULTILINE)
_TYPES_NODE_RE = re.compile(r"^[~^>=<\s]*(\d+)\.")

_UV_DOCKER_RE = re.compile(
    r"^\s*FROM\s+ghcr\.io/astral-sh/uv:(\d+\.\d+(?:\.\d+)?)\b",
    re.MULTILINE,
)
_UV_CI_BLOCK_RE = re.compile(
    r"uses:\s*astral-sh/setup-uv@[^\n]+\n((?:[ \t]+(?:with:|[a-z_-]+:)[^\n]*\n)*)",
    re.MULTILINE,
)
_UV_CI_VER_RE = re.compile(r'^\s+version:\s*["\']?([^"\'\s]+)["\']?\s*$', re.MULTILINE)


def _check_python(root: Path, errors: list[str]) -> None:
    pyproject_path = root / "backend/pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    req = str(pyproject.get("project", {}).get("requires-python", ""))
    match = _PY_REQ_RE.search(req)
    if not match:
        errors.append(
            f"backend/pyproject.toml: cannot read Python X.Y from requires-python={req!r}"
        )
        return
    expected = match.group(1)
    expected_ruff = f"py{expected.replace('.', '')}"

    ruff_ver = pyproject.get("tool", {}).get("ruff", {}).get("target-version")
    if ruff_ver != expected_ruff:
        errors.append(
            f"backend/pyproject.toml [tool.ruff].target-version={ruff_ver!r}; "
            f"expected {expected_ruff!r} to match requires-python>={expected}"
        )

    pyright_ver = pyproject.get("tool", {}).get("pyright", {}).get("pythonVersion")
    if pyright_ver != expected:
        errors.append(
            f"backend/pyproject.toml [tool.pyright].pythonVersion={pyright_ver!r}; "
            f"expected {expected!r} to match requires-python>={expected}"
        )

    py_version_file = root / "backend/.python-version"
    if not py_version_file.is_file():
        errors.append(
            f"backend/.python-version: missing; write {expected!r} so uv run/sync "
            f"pins Python {expected} instead of picking a newer host interpreter"
        )
    else:
        pinned = py_version_file.read_text(encoding="utf-8").strip()
        if pinned != expected:
            errors.append(
                f"backend/.python-version={pinned!r} disagrees with "
                f"backend/pyproject.toml requires-python>={expected}"
            )

    dockerfile_text = (root / "backend/Dockerfile").read_text(encoding="utf-8")
    docker_versions = _PY_DOCKER_RE.findall(dockerfile_text)
    if not docker_versions:
        errors.append("backend/Dockerfile: no FROM python:<X.Y> stage found")
    for found in docker_versions:
        if found != expected:
            errors.append(
                f"backend/Dockerfile: FROM python:{found} disagrees with "
                f"backend/pyproject.toml requires-python>={expected}"
            )

    ci_text = (root / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
    ci_versions = _PY_CI_RE.findall(ci_text)
    if not ci_versions:
        errors.append(".github/workflows/ci.yaml: no python-version entries found")
    for found in ci_versions:
        if found != expected:
            errors.append(
                f".github/workflows/ci.yaml: python-version {found!r} disagrees with "
                f"backend/pyproject.toml requires-python>={expected}"
            )


def _check_pnpm(root: Path, errors: list[str]) -> None:
    pkg = json.loads((root / "frontend/package.json").read_text(encoding="utf-8"))
    pm = str(pkg.get("packageManager", ""))
    match = _PNPM_PM_RE.match(pm)
    if not match:
        errors.append(
            f"frontend/package.json: cannot read pnpm@X.Y.Z from packageManager={pm!r}"
        )
        return
    expected = match.group(1)

    dockerfile_text = (root / "frontend/Dockerfile").read_text(encoding="utf-8")
    docker_versions = _PNPM_DOCKER_RE.findall(dockerfile_text)
    if not docker_versions:
        errors.append(
            f"frontend/Dockerfile: missing pnpm@{expected} (SSOT: frontend/package.json packageManager)"
        )
    for found in docker_versions:
        if found != expected:
            errors.append(
                f"frontend/Dockerfile: pnpm@{found} disagrees with "
                f"frontend/package.json packageManager pnpm@{expected}"
            )

    ci_text = (root / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
    ci_versions = _PNPM_CI_RE.findall(ci_text)
    if not ci_versions:
        errors.append(
            ".github/workflows/ci.yaml: no pnpm/action-setup version entries found"
        )
    for found in ci_versions:
        if found != expected:
            errors.append(
                f".github/workflows/ci.yaml: pnpm/action-setup version={found!r} disagrees "
                f"with frontend/package.json packageManager pnpm@{expected}"
            )


def _check_node(root: Path, errors: list[str]) -> None:
    dockerfile_text = (root / "frontend/Dockerfile").read_text(encoding="utf-8")
    docker_versions = _NODE_DOCKER_RE.findall(dockerfile_text)
    if not docker_versions:
        errors.append("frontend/Dockerfile: no FROM node:<N> base image found")
        return
    expected = docker_versions[0]
    for found in docker_versions[1:]:
        if found != expected:
            errors.append(
                f"frontend/Dockerfile: FROM node:{found} disagrees with FROM node:{expected}"
            )

    ci_text = (root / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
    ci_versions = _NODE_CI_RE.findall(ci_text)
    if not ci_versions:
        errors.append(".github/workflows/ci.yaml: no node-version entries found")
    for found in ci_versions:
        if found != expected:
            errors.append(
                f".github/workflows/ci.yaml: node-version {found!r} disagrees with "
                f"frontend/Dockerfile FROM node:{expected}"
            )

    pkg = json.loads((root / "frontend/package.json").read_text(encoding="utf-8"))
    types_node = str(pkg.get("devDependencies", {}).get("@types/node", ""))
    match = _TYPES_NODE_RE.match(types_node)
    if not match or match.group(1) != expected:
        errors.append(
            f"frontend/package.json: @types/node={types_node!r} disagrees with "
            f"frontend/Dockerfile FROM node:{expected}"
        )


def _check_uv(root: Path, errors: list[str]) -> None:
    dockerfile_text = (root / "backend/Dockerfile").read_text(encoding="utf-8")
    docker_versions = _UV_DOCKER_RE.findall(dockerfile_text)
    if not docker_versions:
        errors.append("backend/Dockerfile: no FROM ghcr.io/astral-sh/uv:<X.Y> stage found")
        return
    expected = docker_versions[0]
    for found in docker_versions[1:]:
        if found != expected:
            errors.append(
                f"backend/Dockerfile: uv:{found} disagrees with uv:{expected}"
            )

    ci_text = (root / ".github/workflows/ci.yaml").read_text(encoding="utf-8")
    blocks = _UV_CI_BLOCK_RE.findall(ci_text)
    if not blocks:
        errors.append(".github/workflows/ci.yaml: no astral-sh/setup-uv entries found")
        return
    for block in blocks:
        match = _UV_CI_VER_RE.search(block)
        if not match:
            errors.append(
                f".github/workflows/ci.yaml: astral-sh/setup-uv missing version={expected!r} "
                f"(SSOT: backend/Dockerfile uv:{expected})"
            )
            continue
        found = match.group(1)
        if found != expected:
            errors.append(
                f".github/workflows/ci.yaml: astral-sh/setup-uv version={found!r} disagrees "
                f"with backend/Dockerfile uv:{expected}"
            )


def check(root: Path) -> list[str]:
    root = root.resolve()
    errors: list[str] = []
    _check_python(root, errors)
    _check_pnpm(root, errors)
    _check_node(root, errors)
    _check_uv(root, errors)
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    errors = check(args.root)
    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
    print(f"Toolchain version sync: {'FAIL' if errors else 'PASS'}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
