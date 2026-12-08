#!/usr/bin/env bash
# Exercise scripts/post-merge.sh in a disposable repository with a stub
# `gitnexus`: the index refresh starts only in the main checkout of a
# repository that already has an index, and the hook never fails a merge.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$ROOT/tests/scripts/lib/git_isolation.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

REPO="$TMP/repo"
LINKED="$TMP/linked"
BIN="$TMP/bin"
EMPTY_BIN="$TMP/empty-bin"
CALLS="$TMP/calls.log"
mkdir -p "$REPO/scripts" "$BIN" "$EMPTY_BIN"

cat > "$BIN/gitnexus" <<'SH'
#!/usr/bin/env bash
printf '%s @ %s | GIT_DIR=%s\n' "$*" "$PWD" "${GIT_DIR:-unset}" >> "$GITNEXUS_CALLS"
exit "${GITNEXUS_EXIT:-0}"
SH
chmod +x "$BIN/gitnexus"
# Tools the hook needs, without any gitnexus or npx on PATH.
for tool in git bash env dirname basename cat mkdir rm rmdir nohup sleep kill sh; do
    tool_path="$(command -v "$tool")"
    ln -s "$tool_path" "$EMPTY_BIN/$tool"
done

git init -q "$REPO"
git -C "$REPO" checkout -q -b main
git -C "$REPO" config user.name Test
git -C "$REPO" config user.email test@example.test
cp "$ROOT/scripts/post-merge.sh" "$REPO/scripts/post-merge.sh"
chmod +x "$REPO/scripts/post-merge.sh"
printf '.gitnexus/\n' > "$REPO/.gitignore"
git -C "$REPO" add .
git -C "$REPO" -c core.hooksPath=/dev/null commit -qm fixture
git -C "$REPO" worktree add -qb linked-branch "$LINKED" main
REPO_REAL="$(cd "$REPO" && pwd -P)"

fail() {
    echo "FAIL: $1" >&2
    [ -f "$TMP/output" ] && cat "$TMP/output" >&2
    [ -f "$CALLS" ] && cat "$CALLS" >&2
    exit 1
}

# run_hook <cwd> [VAR=value ...]: run the hook the way git does (squash flag
# argument), with the stub on PATH unless PATH is overridden.
run_hook() {
    local cwd="$1"; shift
    : > "$CALLS"
    (cd "$cwd" && env GITNEXUS_CALLS="$CALLS" PATH="$BIN:$PATH" "$@" \
        bash "$cwd/scripts/post-merge.sh" 0) > "$TMP/output" 2>&1
}

wait_for_call() {
    local tries=0
    while [ ! -s "$CALLS" ] && [ "$tries" -lt 50 ]; do
        sleep 0.1
        tries=$((tries + 1))
    done
    [ -s "$CALLS" ]
}

expect_no_call() {
    local label="$1"
    sleep 0.5
    if [ -s "$CALLS" ]; then
        fail "$label must not start an index refresh"
    fi
}

# 1. No index yet: the repository has not opted in.
run_hook "$REPO" || fail 'hook must exit 0 without an index'
expect_no_call 'a repository without .gitnexus'

mkdir "$REPO/.gitnexus" "$LINKED/.gitnexus"

# 2. Main checkout with an index: refresh runs from the repository root, with
#    the documented flags, and without git's hook environment.
run_hook "$REPO" GIT_DIR="$REPO/.git" || fail 'hook must exit 0 in the main checkout'
wait_for_call || fail 'main checkout with an index must start a refresh'
EXPECTED="analyze --no-stats --skip-agents-md @ $REPO_REAL | GIT_DIR=unset"
if [ "$(cat "$CALLS")" != "$EXPECTED" ]; then
    fail "refresh must run '$EXPECTED'"
fi
if ! grep -Fq 'gitnexus-refresh.log' "$TMP/output"; then
    fail 'hook must say where the refresh log is'
fi

# 3. Linked worktree: the index belongs to the main checkout.
run_hook "$LINKED" || fail 'hook must exit 0 in a linked worktree'
expect_no_call 'a linked worktree'

# 4. Opt-out.
run_hook "$REPO" REFRESH_GITNEXUS=0 || fail 'hook must exit 0 when disabled'
expect_no_call 'REFRESH_GITNEXUS=0'

# 5. A failing analyzer does not fail the hook.
run_hook "$REPO" GITNEXUS_EXIT=9 || fail 'hook must exit 0 when the analyzer fails'
wait_for_call || fail 'the failing analyzer must still have been started'

# 6. No gitnexus and no npx: skip with a message, still exit 0.
run_hook "$REPO" PATH="$EMPTY_BIN" || fail 'hook must exit 0 without gitnexus'
expect_no_call 'a machine without gitnexus'
if ! grep -Fq 'gitnexus not found' "$TMP/output"; then
    fail 'hook must say that gitnexus was not found'
fi

# 7. A refresh that is still running is not started twice.
LOCK_DIR="$(git -C "$REPO" rev-parse --git-path gitnexus-refresh.lock)"
case "$LOCK_DIR" in /*) ;; *) LOCK_DIR="$REPO/$LOCK_DIR" ;; esac
mkdir -p "$LOCK_DIR"
sleep 30 &
HOLDER=$!
printf '%s\n' "$HOLDER" > "$LOCK_DIR/pid"
run_hook "$REPO" || fail 'hook must exit 0 while a refresh is running'
expect_no_call 'a second refresh while one is running'
kill "$HOLDER" 2>/dev/null || true
wait "$HOLDER" 2>/dev/null || true

# 8. A lock left by a dead process is taken over.
run_hook "$REPO" || fail 'hook must exit 0 with a stale lock'
wait_for_call || fail 'a stale lock must not block the refresh'

echo 'PASS: post-merge refreshes the index only in an indexed main checkout and never fails the merge'
