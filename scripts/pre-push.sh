#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
# git exports GIT_DIR (and friends) to hooks run from a linked worktree. Left in
# place, every git command the checks start in another directory, such as the
# fixture repositories of tests/scripts, acts on this repository instead. The
# hook's own git calls resolve the repository from the working directory.
cd "$REPO_ROOT"
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)
RUN_BACKEND="${RUN_BACKEND:-1}"
RUN_FRONTEND="${RUN_FRONTEND:-1}"
PUSHED_REFS="$(mktemp)"
trap 'rm -f "$PUSHED_REFS"' EXIT
cat > "$PUSHED_REFS"

# Ref-only pushes carry no unchecked commits: branch deletions, and tags whose
# commit is already on a remote-tracking branch (e.g. a release tag on the
# merged master commit). stdin lines: <local ref> <local sha> <remote ref>
# <remote sha>. Keep the captured refs so backend-change detection can reuse
# them after the ref-only check.
ref_only_push() {
    local refs_file="$1" local_ref local_sha remote_ref _remote_sha commit seen=0
    while read -r local_ref local_sha remote_ref _remote_sha; do
        [ -n "$local_ref" ] || continue
        seen=1
        [[ "$local_sha" =~ ^0+$ ]] && continue
        [[ "$remote_ref" == refs/tags/* ]] || return 1
        commit="$(git rev-parse --verify --quiet "$local_sha^{commit}")" || return 1
        [ -n "$(git for-each-ref --contains "$commit" --count=1 refs/remotes)" ] || return 1
    done < "$refs_file"
    [ "$seen" = 1 ]
}

# True when the pushed commits change any of the given paths, or when the
# diff cannot be established (so the caller runs the fuller check).
# Usage: changes_pushed <refs file> <path>...
changes_pushed() {
    local refs_file="$1"; shift
    local local_ref local_sha _remote_ref remote_sha base_ref base_commit commit seen=0
    while read -r local_ref local_sha _remote_ref remote_sha; do
        [ -n "$local_ref" ] || continue
        seen=1
        [[ "$local_sha" =~ ^0+$ ]] && continue

        if [[ "$remote_sha" =~ ^0+$ ]]; then
            base_ref="$(git for-each-ref --format='%(upstream)' "$local_ref")" || return 0
            [ -n "$base_ref" ] || return 0
            base_commit="$(git rev-parse --verify --quiet "$base_ref^{commit}")" || return 0
        else
            base_commit="$(git rev-parse --verify --quiet "$remote_sha^{commit}")" || return 0
        fi
        commit="$(git rev-parse --verify --quiet "$local_sha^{commit}")" || return 0

        if ! git -C "$REPO_ROOT" diff --quiet "$base_commit" "$commit" -- "$@"; then
            return 0
        fi
    done < "$refs_file"

    # Empty input or only deletions cannot establish a clean diff.
    [ "$seen" = 1 ] || return 0
    return 1
}

if ref_only_push "$PUSHED_REFS"; then
    echo "pre-push: ref-only push; skipping checks"
    exit 0
fi

MISSING_DEPENDENCIES=0
if [ "$RUN_BACKEND" = "1" ] && [ ! -d "$REPO_ROOT/backend/.venv" ]; then
    echo "ERROR: backend/.venv not found. Run 'scripts/bootstrap-worktree.sh' first." >&2
    MISSING_DEPENDENCIES=1
fi
if [ "$RUN_FRONTEND" = "1" ] && [ ! -d "$REPO_ROOT/frontend/node_modules" ]; then
    echo "ERROR: frontend/node_modules not found. Run 'scripts/bootstrap-worktree.sh' first." >&2
    MISSING_DEPENDENCIES=1
fi
if [ "$MISSING_DEPENDENCIES" = "1" ]; then
    exit 1
fi

echo "=== Branch & Commit Message Checks ==="
python3 "$REPO_ROOT/scripts/check_pushed_commits.py" "$PUSHED_REFS"

echo "=== Documentation & Workflow Tool Checks ==="
python3 "$REPO_ROOT/scripts/check_docs.py" --root "$REPO_ROOT"
python3 "$REPO_ROOT/tests/scripts/run_python_tests.py" standalone
# The shell tests exercise the hooks and CI tooling themselves; CI runs them
# on every change, here they run only when a push can affect them.
if changes_pushed "$PUSHED_REFS" scripts/ tests/scripts/ .github/; then
    echo "-> shell script tests (tooling changes or diff unavailable)"
    bash "$REPO_ROOT/tests/scripts/run_shell_tests.sh" standalone
else
    echo "-> shell script tests: skipped (no changes under scripts/, tests/scripts/, .github/)"
fi

echo "=== SSOT Sync Checks ==="
"$REPO_ROOT/scripts/check-env-sync.sh"
"$REPO_ROOT/scripts/check-csp-sync.sh"
"$REPO_ROOT/scripts/sync-docker-image-assets.sh" --check
python3 "$REPO_ROOT/scripts/check_toolchain_sync.py" --root "$REPO_ROOT"

echo "=== Repo Hygiene Check ==="
# Use the repository ignore rules so this gate follows new runtime/cache rules.
# --cached also catches ignored files added with git add -f.
IGNORED_TRACKED=$(git -C "$REPO_ROOT" ls-files --cached --ignored --exclude-per-directory=.gitignore)
if [ -n "$IGNORED_TRACKED" ]; then
    echo "ERROR: 已追蹤檔案命中忽略規則：" >&2
    echo "$IGNORED_TRACKED" >&2
    echo "修法：git rm --cached <file>；應版控的範本則調整 .gitignore" >&2
    exit 1
fi

if [ "$RUN_BACKEND" = "1" ]; then
    echo "=== Backend Checks ==="
    cd "$REPO_ROOT/backend"
    echo "-> ruff check"
    uv run ruff check .
    echo "-> ruff format"
    uv run ruff format --check .
    echo "-> pyright"
    uv run pyright
    if changes_pushed "$PUSHED_REFS" backend/; then
        echo "-> backend tests: CI suites (backend changes or diff unavailable)"
        "$REPO_ROOT/scripts/dev-test.sh" --ci
    else
        echo "-> backend tests: unit suite (no backend changes)"
        "$REPO_ROOT/scripts/dev-test.sh" --ci --suite unit
    fi
fi

if [ "$RUN_FRONTEND" = "1" ]; then
    echo "=== Frontend Checks ==="
    cd "$REPO_ROOT/frontend"
    echo "-> eslint"
    pnpm run lint
    echo "-> build (tsc + vite)"
    pnpm run build
    echo "-> vitest (coverage)"
    pnpm run test --coverage --coverage.reporter=text-summary
fi

echo "=== All checks passed ==="
