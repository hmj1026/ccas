#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$TMP/source/scripts" "$TMP/source/frontend" "$TMP/source/backend" "$TMP/bin"
touch "$TMP/source/frontend/.keep" "$TMP/source/backend/.keep"
cp "$ROOT/scripts/bootstrap-worktree.sh" "$TMP/source/scripts/"
cp "$ROOT/scripts/setup-hooks.sh" "$TMP/source/scripts/"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/source/scripts/pre-commit.sh"
printf '#!/usr/bin/env bash\nexit 0\n' > "$TMP/source/scripts/pre-push.sh"
chmod +x "$TMP/source/scripts/pre-commit.sh" "$TMP/source/scripts/pre-push.sh"

cat > "$TMP/bin/pnpm" <<'SH'
#!/usr/bin/env bash
printf 'pnpm %s @ %s\n' "$*" "$PWD" >> "$BOOTSTRAP_LOG"
if [ "${FAIL_COMMAND:-}" = 'pnpm' ]; then
    exit 17
fi
SH
cat > "$TMP/bin/uv" <<'SH'
#!/usr/bin/env bash
printf 'uv %s @ %s\n' "$*" "$PWD" >> "$BOOTSTRAP_LOG"
if [ "${FAIL_COMMAND:-}" = 'uv' ]; then
    exit 23
fi
SH
chmod +x "$TMP/bin/pnpm" "$TMP/bin/uv"

git -C "$TMP/source" init -q
git -C "$TMP/source" config user.name Test
git -C "$TMP/source" config user.email test@example.test
git -C "$TMP/source" add .
git -C "$TMP/source" commit -qm fixture
git -C "$TMP/source" worktree add -qb bootstrap-probe "$TMP/linked" HEAD

if ! BOOTSTRAP_LOG="$TMP/commands.log" PATH="$TMP/bin:$PATH" \
    bash -c 'cd "$1" && "$2"' _ "$TMP" "$TMP/linked/scripts/bootstrap-worktree.sh" \
    > "$TMP/output" 2>&1; then
    cat "$TMP/output" >&2
    exit 1
fi
EXPECTED="$TMP/expected.log"
LINKED_FRONTEND="$(cd "$TMP/linked/frontend" && pwd -P)"
LINKED_BACKEND="$(cd "$TMP/linked/backend" && pwd -P)"
printf 'pnpm install --frozen-lockfile @ %s/frontend\nuv sync --frozen @ %s/backend\n' \
    "${LINKED_FRONTEND%/frontend}" "${LINKED_BACKEND%/backend}" > "$EXPECTED"
if ! diff -u "$EXPECTED" "$TMP/commands.log"; then
    echo 'FAIL: bootstrap must install frontend and backend dependencies in order' >&2
    cat "$TMP/output" >&2
    exit 1
fi

HOOKS_DIR="$(git -C "$TMP/linked" rev-parse --git-path hooks)"
if [ ! -x "$HOOKS_DIR/pre-commit" ] || [ ! -x "$HOOKS_DIR/pre-push" ]; then
    echo 'FAIL: bootstrap must install both Git hooks' >&2
    cat "$TMP/output" >&2
    exit 1
fi

: > "$TMP/commands.log"
if ! BOOTSTRAP_LOG="$TMP/commands.log" PATH="$TMP/bin:$PATH" \
    bash -c 'cd "$1" && "$2"' _ "$TMP" "$TMP/linked/scripts/bootstrap-worktree.sh" \
    > "$TMP/output" 2>&1; then
    cat "$TMP/output" >&2
    exit 1
fi
if [ "$(wc -l < "$TMP/commands.log" | tr -d ' ')" -ne 2 ]; then
    echo 'FAIL: repeated bootstrap must complete all dependency steps' >&2
    cat "$TMP/output" "$TMP/commands.log" >&2
    exit 1
fi

rm -f "$HOOKS_DIR/pre-commit" "$HOOKS_DIR/pre-push"
: > "$TMP/commands.log"
if BOOTSTRAP_LOG="$TMP/commands.log" FAIL_COMMAND=uv PATH="$TMP/bin:$PATH" \
    bash -c 'cd "$1" && "$2"' _ "$TMP" "$TMP/linked/scripts/bootstrap-worktree.sh" \
    > "$TMP/output" 2>&1; then
    echo 'FAIL: bootstrap must stop after a failing step' >&2
    exit 1
fi
if ! grep -Fq 'Worktree bootstrap step failed: backend dependencies (uv sync --frozen)' "$TMP/output"; then
    echo 'FAIL: bootstrap failure must name its step' >&2
    cat "$TMP/output" >&2
    exit 1
fi
if [ -x "$HOOKS_DIR/pre-commit" ] || [ -x "$HOOKS_DIR/pre-push" ] || \
    [ "$(wc -l < "$TMP/commands.log" | tr -d ' ')" -ne 2 ]; then
    echo 'FAIL: bootstrap must stop before Git hook installation after a failed dependency step' >&2
    cat "$TMP/output" "$TMP/commands.log" >&2
    exit 1
fi

echo 'PASS: worktree bootstrap resolves linked worktrees, installs dependencies and hooks, repeats safely, and stops with a named failure'
