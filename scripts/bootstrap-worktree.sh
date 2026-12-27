#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel)"

install_frontend_dependencies() {
    (cd "$REPO_ROOT/frontend" && pnpm install --frozen-lockfile)
}

sync_backend_dependencies() {
    (cd "$REPO_ROOT/backend" && uv sync --frozen)
}

install_git_hooks() {
    (cd "$REPO_ROOT" && "$REPO_ROOT/scripts/setup-hooks.sh")
}

run_step() {
    local name="$1"
    local status
    shift

    printf '=== %s ===\n' "$name"
    if "$@"; then
        return 0
    else
        status=$?
    fi

    printf 'ERROR: Worktree bootstrap step failed: %s (exit %s)\n' "$name" "$status" >&2
    exit "$status"
}

run_step 'frontend dependencies (pnpm install --frozen-lockfile)' install_frontend_dependencies
run_step 'backend dependencies (uv sync --frozen)' sync_backend_dependencies
run_step 'Git hook installation (scripts/setup-hooks.sh)' install_git_hooks

printf 'Worktree dependencies and Git hooks are ready.\n'
