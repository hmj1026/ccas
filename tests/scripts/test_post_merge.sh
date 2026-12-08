#!/usr/bin/env bash
# Exercise scripts/post-merge.sh in a disposable repository with a stub
# `gitnexus`: the index refresh starts only in the main checkout of a
# repository that already has an index, runs in the background under a lock
# that admits one refresh at a time, and never fails a merge.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$ROOT/tests/scripts/lib/git_isolation.sh"
TMP="$(mktemp -d)"
HOLDER=""
cleanup() {
    if [ -n "$HOLDER" ]; then
        kill "$HOLDER" 2>/dev/null || true
    fi
    rm -rf "$TMP"
}
trap cleanup EXIT

REPO="$TMP/repo"
LINKED="$TMP/linked"
BIN="$TMP/bin"
EMPTY_BIN="$TMP/empty-bin"
CALLS="$TMP/calls.log"
mkdir -p "$REPO/scripts" "$BIN" "$EMPTY_BIN"

# The stub records its start, then stays alive while $GITNEXUS_HOLD exists (at
# most 10 s), so a test decides how long a refresh "runs".
cat > "$BIN/gitnexus" <<'SH'
#!/usr/bin/env bash
printf '%s @ %s | GIT_DIR=%s\n' "$*" "$PWD" "${GIT_DIR:-unset}" >> "$GITNEXUS_CALLS"
tries=0
while [ -n "${GITNEXUS_HOLD:-}" ] && [ -e "$GITNEXUS_HOLD" ] && [ "$tries" -lt 100 ]; do
    sleep 0.1
    tries=$((tries + 1))
done
exit "${GITNEXUS_EXIT:-0}"
SH
chmod +x "$BIN/gitnexus"
# Tools the hook needs, without any gitnexus or npx on PATH.
for tool in git bash env dirname basename cat mkdir mv rm rmdir find sleep kill sh; do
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
LOCK_DIR="$REPO_REAL/.git/gitnexus-refresh.lock"
LOG_FILE="$REPO_REAL/.git/gitnexus-refresh.log"
HOLD="$TMP/hold"

fail() {
    echo "FAIL: $1" >&2
    [ -f "$TMP/output" ] && cat "$TMP/output" >&2
    [ -f "$CALLS" ] && cat "$CALLS" >&2
    exit 1
}

# hook <cwd> [VAR=value ...]: run the hook the way git does (squash flag
# argument), with the stub on PATH unless PATH is overridden.
hook() {
    local cwd="$1"; shift
    (cd "$cwd" && env GITNEXUS_CALLS="$CALLS" PATH="$BIN:$PATH" "$@" \
        bash "$cwd/scripts/post-merge.sh" 0)
}

run_hook() {
    : > "$CALLS"
    hook "$@" > "$TMP/output" 2>&1
}

# wait_until <description> <command...>: poll for up to 10 s.
wait_until() {
    local description="$1" tries=0; shift
    until "$@"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 100 ]; then
            fail "timed out waiting until $description"
        fi
        sleep 0.1
    done
}

called() { [ -s "$CALLS" ]; }
lock_released() { [ ! -e "$LOCK_DIR" ]; }
lock_has_pid() { [ -s "$LOCK_DIR/pid" ]; }
call_count() { grep -c . "$CALLS" || true; }

# The hook returned without starting a refresh: nothing is running (no lock)
# and the stub was never called. The lock is taken before the hook returns, so
# its absence right after the hook is decisive, not a matter of timing.
expect_not_started() {
    local label="$1"
    if [ -e "$LOCK_DIR" ] || [ -s "$CALLS" ]; then
        fail "$label must not start an index refresh"
    fi
}

# 1. No index yet: the repository has not opted in.
run_hook "$REPO" || fail 'hook must exit 0 without an index'
expect_not_started 'a repository without .gitnexus'

mkdir "$REPO/.gitnexus" "$LINKED/.gitnexus"

# 2. Main checkout with an index: the hook returns while the refresh is still
#    running, the lock names the live background process, and the refresh runs
#    from the repository root with the documented flags and without git's hook
#    environment. The lock is released when the refresh ends.
: > "$HOLD"
run_hook "$REPO" GIT_DIR="$REPO/.git" GITNEXUS_HOLD="$HOLD" \
    || fail 'hook must exit 0 in the main checkout'
wait_until 'the refresh has started' called
if [ ! -e "$HOLD" ] || [ ! -d "$LOCK_DIR" ]; then
    fail 'hook must return while the refresh is still running and holding the lock'
fi
wait_until 'the lock records its owner' lock_has_pid
OWNER="$(cat "$LOCK_DIR/pid")"
if ! kill -0 "$OWNER" 2>/dev/null; then
    fail "lock must name the live background refresh (pid $OWNER is not running)"
fi
EXPECTED="analyze --no-stats --skip-agents-md @ $REPO_REAL | GIT_DIR=unset"
if [ "$(cat "$CALLS")" != "$EXPECTED" ]; then
    fail "refresh must run '$EXPECTED'"
fi
if ! grep -Fq "$LOG_FILE" "$TMP/output"; then
    fail 'hook must say where the refresh log is'
fi

# 3. A second hook while the first refresh runs is skipped.
hook "$REPO" > "$TMP/output" 2>&1 || fail 'hook must exit 0 while a refresh is running'
if [ "$(call_count)" != "1" ] || ! grep -Fq 'already running' "$TMP/output"; then
    fail 'a second refresh must not start while one is running'
fi
rm -f "$HOLD"
wait_until 'the finished refresh releases the lock' lock_released

# 4. Linked worktree: the index belongs to the main checkout.
run_hook "$LINKED" || fail 'hook must exit 0 in a linked worktree'
expect_not_started 'a linked worktree'

# 5. Opt-out.
run_hook "$REPO" REFRESH_GITNEXUS=0 || fail 'hook must exit 0 when disabled'
expect_not_started 'REFRESH_GITNEXUS=0'

# 6. A failing analyzer does not fail the hook; the log records its status and
#    the lock is released.
run_hook "$REPO" GITNEXUS_EXIT=9 || fail 'hook must exit 0 when the analyzer fails'
wait_until 'the failing refresh has started' called
wait_until 'the failed refresh releases the lock' lock_released
if ! grep -Fq 'gitnexus analyze exited 9' "$LOG_FILE"; then
    fail 'the log must record the analyzer exit status'
fi

# 7. No gitnexus and no npx: skip with a message, still exit 0.
run_hook "$REPO" PATH="$EMPTY_BIN" || fail 'hook must exit 0 without gitnexus'
expect_not_started 'a machine without gitnexus'
if ! grep -Fq 'gitnexus not found' "$TMP/output"; then
    fail 'hook must say that gitnexus was not found'
fi

# 8. A fresh lock without a pid belongs to a hook that is starting: skipped.
mkdir "$LOCK_DIR"
run_hook "$REPO" || fail 'hook must exit 0 while another hook is starting'
if ! grep -Fq 'already running' "$TMP/output" || [ -s "$CALLS" ] || \
    [ ! -d "$LOCK_DIR" ] || [ -e "$LOCK_DIR/pid" ]; then
    fail 'a lock that has no pid yet must be left alone'
fi
rmdir "$LOCK_DIR"

# 9. A lock held by a live process is respected.
mkdir "$LOCK_DIR"
sleep 30 &
HOLDER=$!
printf '%s\n' "$HOLDER" > "$LOCK_DIR/pid"
run_hook "$REPO" || fail 'hook must exit 0 while a refresh is running'
if [ -s "$CALLS" ] || [ "$(cat "$LOCK_DIR/pid")" != "$HOLDER" ]; then
    fail 'a lock held by a live process must be respected'
fi
kill "$HOLDER" 2>/dev/null || true
wait "$HOLDER" 2>/dev/null || true
HOLDER=""

# 10. The same lock, now that its process is dead, is taken over.
run_hook "$REPO" || fail 'hook must exit 0 with a stale lock'
wait_until 'a stale lock is taken over' called
wait_until 'the takeover refresh releases the lock' lock_released

# 11. Hooks started together start exactly one refresh.
: > "$CALLS"
: > "$HOLD"
PIDS=()
for n in 1 2 3 4 5; do
    hook "$REPO" GITNEXUS_HOLD="$HOLD" > "$TMP/concurrent-$n.out" 2>&1 &
    PIDS+=("$!")
done
for pid in "${PIDS[@]}"; do
    wait "$pid" || fail 'every concurrent hook must exit 0'
done
wait_until 'a concurrent refresh has started' called
sleep 0.5
STARTED="$(call_count)"
rm -f "$HOLD"
wait_until 'the concurrent refresh releases the lock' lock_released
if [ "$STARTED" != "1" ]; then
    fail "hooks started together must start exactly one refresh, got $STARTED"
fi

# 12. The pid file is a hint. A dead value must not admit another analyze
#     while the first refresh is still inside its critical section.
: > "$CALLS"
: > "$HOLD"
run_hook "$REPO" GITNEXUS_HOLD="$HOLD" \
    || fail 'hook must exit 0 before the dead-pid probe'
wait_until 'the guarded refresh has started' called
wait_until 'the guarded refresh recorded a pid' lock_has_pid
printf '999999\n' > "$LOCK_DIR/pid"
hook "$REPO" > "$TMP/output" 2>&1 \
    || fail 'hook must exit 0 when the published pid is dead'
sleep 0.3
if [ "$(call_count)" != "1" ]; then
    fail "a dead published pid must not start a second refresh, got $(call_count)"
fi
rm -f "$HOLD"
wait_until 'the guarded refresh releases the lock' lock_released

echo 'PASS: post-merge refreshes the index only in an indexed main checkout, one at a time, and never fails the merge'
