#!/usr/bin/env bash
# Exercise hook installation and worktree resolution in a disposable repository.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$ROOT/tests/scripts/lib/git_isolation.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
TMP_ROOT="$(cd "$TMP" && pwd -P)"

REPO="$TMP/repo"
PRE_COMMIT_WT="$TMP/pre-commit-worktree"
PRE_PUSH_WT="$TMP/pre-push-worktree"
MISSING_WT="$TMP/missing-hook-worktree"
ZERO=0000000000000000000000000000000000000000
mkdir -p "$REPO/scripts"
git init -q --bare "$TMP/origin.git"
git init -q "$REPO"
git -C "$REPO" checkout -q -b main
git -C "$REPO" config user.name Test
git -C "$REPO" config user.email test@example.test

cp "$ROOT/scripts/setup-hooks.sh" "$REPO/scripts/setup-hooks.sh"
chmod +x "$REPO/scripts/setup-hooks.sh"
cat > "$REPO/scripts/pre-commit.sh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' 'MAIN_PRE_COMMIT'
SH
cat > "$REPO/scripts/pre-push.sh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' 'MAIN_PRE_PUSH'
SH
chmod +x "$REPO/scripts/pre-commit.sh" "$REPO/scripts/pre-push.sh"
cp "$REPO/scripts/pre-commit.sh" "$TMP/main-pre-commit.before"
cp "$REPO/scripts/pre-push.sh" "$TMP/main-pre-push.before"
git -C "$REPO" add scripts
(cd "$REPO" && git -c core.hooksPath=/dev/null commit -q -m initial)
git -C "$REPO" remote add origin "$TMP/origin.git"
git -C "$REPO" push -q -u origin main

fail() {
    echo "FAIL: $1" >&2
    if [[ -n "${2:-}" && -f "$2" ]]; then
        cat "$2" >&2
    fi
    exit 1
}

install_hooks() {
    local worktree="$1"
    if ! (cd "$worktree" && bash scripts/setup-hooks.sh) > "$TMP/installer-output" 2>&1; then
        fail "installer failed from $worktree" "$TMP/installer-output"
    fi
}

resolve_hooks_dir() {
    local worktree="$1"
    local hooks_path
    hooks_path="$(git -C "$worktree" rev-parse --git-path hooks)"
    (cd "$worktree" && cd "$hooks_path" && pwd -P)
}

# Resolve and validate the directory before the installer can write to it.
HOOKS_DIR="$(resolve_hooks_dir "$REPO")"
if [[ "$HOOKS_DIR" != "$TMP_ROOT"/* ]]; then
    fail "resolved hooks directory is outside the disposable fixture: $HOOKS_DIR"
fi

# Install once from the main checkout; the shared directory is used by all
# linked worktrees.
install_hooks "$REPO"

git -C "$REPO" worktree add -q -b pre-commit-marker "$PRE_COMMIT_WT" main
cat > "$PRE_COMMIT_WT/scripts/pre-commit.sh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' 'WORKTREE_PRE_COMMIT_MARKER'
SH
chmod +x "$PRE_COMMIT_WT/scripts/pre-commit.sh"
git -C "$PRE_COMMIT_WT" add scripts/pre-commit.sh
if ! git -C "$PRE_COMMIT_WT" commit -m 'mark linked pre-commit hook' > "$TMP/pre-commit-output" 2>&1; then
    fail 'linked worktree pre-commit must succeed' "$TMP/pre-commit-output"
fi
if ! grep -Fxq 'WORKTREE_PRE_COMMIT_MARKER' "$TMP/pre-commit-output"; then
    fail 'linked worktree pre-commit must run its own script' "$TMP/pre-commit-output"
fi
if grep -Fxq 'WORKTREE_PRE_COMMIT_MARKER' "$REPO/scripts/pre-commit.sh"; then
    fail 'main checkout pre-commit script must remain unmarked'
fi

git -C "$REPO" worktree add -q -b pre-push-marker "$PRE_PUSH_WT" main
cat > "$PRE_PUSH_WT/scripts/pre-push.sh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$@" > "$HOOK_ARGS_FILE"
cat > "$HOOK_STDIN_FILE"
printf '%s\n' 'WORKTREE_PRE_PUSH_MARKER'
exit "${HOOK_EXIT_STATUS:-0}"
SH
chmod +x "$PRE_PUSH_WT/scripts/pre-push.sh"
git -C "$PRE_PUSH_WT" add scripts/pre-push.sh
(cd "$PRE_PUSH_WT" && git commit -q -m 'mark linked pre-push hook') \
    > "$TMP/pre-push-commit-output" 2>&1
PUSH_SHA="$(git -C "$PRE_PUSH_WT" rev-parse HEAD)"
if ! HOOK_ARGS_FILE="$TMP/push-args" HOOK_STDIN_FILE="$TMP/push-stdin" \
    git -C "$PRE_PUSH_WT" push --quiet origin \
        refs/heads/pre-push-marker:refs/heads/pre-push-marker \
        > "$TMP/push-output" 2>&1; then
    fail 'linked worktree push must succeed' "$TMP/push-output"
fi
if ! grep -Fxq 'WORKTREE_PRE_PUSH_MARKER' "$TMP/push-output"; then
    fail 'linked worktree pre-push must run its own script' "$TMP/push-output"
fi
if grep -Fxq 'WORKTREE_PRE_PUSH_MARKER' "$REPO/scripts/pre-push.sh"; then
    fail 'main checkout pre-push script must remain unmarked'
fi
printf 'origin\n%s\n' "$TMP/origin.git" > "$TMP/expected-push-args"
printf 'refs/heads/pre-push-marker %s refs/heads/pre-push-marker %s\n' \
    "$PUSH_SHA" "$ZERO" > "$TMP/expected-push-stdin"
if ! cmp -s "$TMP/expected-push-args" "$TMP/push-args"; then
    fail 'pre-push arguments must pass through unchanged' "$TMP/push-output"
fi
if ! cmp -s "$TMP/expected-push-stdin" "$TMP/push-stdin"; then
    fail 'pre-push pushed-refs lines must pass through unchanged' "$TMP/push-output"
fi

# Invoke the installed entry directly with distinctive arguments and refs to
# verify byte-for-byte stdin/argument forwarding and the exec exit status.
printf 'refs/heads/topic local-sha refs/heads/topic remote-sha\nsecond ref line\n' \
    > "$TMP/direct-stdin-expected"
printf 'remote name\nremote url with spaces\n' > "$TMP/direct-args-expected"
if (
    cd "$PRE_PUSH_WT"
    cat "$TMP/direct-stdin-expected" | \
        HOOK_ARGS_FILE="$TMP/direct-args" \
        HOOK_STDIN_FILE="$TMP/direct-stdin" \
        HOOK_EXIT_STATUS=37 "$HOOKS_DIR/pre-push" \
        'remote name' 'remote url with spaces'
) > "$TMP/direct-output" 2>&1; then
    fail 'pre-push entry must return the script exit status' "$TMP/direct-output"
else
    DIRECT_STATUS=$?
fi
if [[ "$DIRECT_STATUS" -ne 37 ]]; then
    fail "pre-push entry returned $DIRECT_STATUS instead of 37" "$TMP/direct-output"
fi
if ! cmp -s "$TMP/direct-args-expected" "$TMP/direct-args"; then
    fail 'pre-push entry must preserve hook arguments' "$TMP/direct-output"
fi
if ! cmp -s "$TMP/direct-stdin-expected" "$TMP/direct-stdin"; then
    fail 'pre-push entry must preserve hook stdin' "$TMP/direct-output"
fi

git -C "$REPO" worktree add -q -b missing-hook "$MISSING_WT" main
rm "$MISSING_WT/scripts/pre-push.sh"
MISSING_ROOT="$(git -C "$MISSING_WT" rev-parse --show-toplevel)"
if (
    cd "$MISSING_WT"
    "$HOOKS_DIR/pre-push" origin "$TMP/origin.git"
) > "$TMP/missing-output" 2>&1; then
    fail 'missing worktree hook script must fail' "$TMP/missing-output"
fi
if ! grep -Fxq "pre-push: hook script not found: $MISSING_ROOT/scripts/pre-push.sh" \
    "$TMP/missing-output"; then
    fail 'missing hook error must name the worktree script path' "$TMP/missing-output"
fi
rm "$MISSING_WT/scripts/pre-commit.sh"
if (
    cd "$MISSING_WT"
    "$HOOKS_DIR/pre-commit"
) > "$TMP/missing-pre-commit-output" 2>&1; then
    fail 'missing worktree pre-commit script must fail' "$TMP/missing-pre-commit-output"
fi
if ! grep -Fxq "pre-commit: hook script not found: $MISSING_ROOT/scripts/pre-commit.sh" \
    "$TMP/missing-pre-commit-output"; then
    fail 'missing pre-commit error must name the worktree script path' \
        "$TMP/missing-pre-commit-output"
fi

# post-merge runs after the merge is done, so a worktree whose branch has no
# scripts/post-merge.sh must not fail; a worktree that has one runs its own.
if [[ ! -x "$HOOKS_DIR/post-merge" ]]; then
    fail 'installer must install the post-merge entry'
fi
if ! (
    cd "$MISSING_WT"
    "$HOOKS_DIR/post-merge" 0
) > "$TMP/missing-post-merge-output" 2>&1; then
    fail 'missing worktree post-merge script must not fail' "$TMP/missing-post-merge-output"
fi
cat > "$PRE_COMMIT_WT/scripts/post-merge.sh" <<'SH'
#!/usr/bin/env bash
printf 'WORKTREE_POST_MERGE_MARKER %s\n' "$1"
SH
chmod +x "$PRE_COMMIT_WT/scripts/post-merge.sh"
if ! (
    cd "$PRE_COMMIT_WT"
    "$HOOKS_DIR/post-merge" 0
) > "$TMP/post-merge-output" 2>&1; then
    fail 'post-merge entry must run' "$TMP/post-merge-output"
fi
if ! grep -Fxq 'WORKTREE_POST_MERGE_MARKER 0' "$TMP/post-merge-output"; then
    fail 'post-merge entry must run the worktree script with its argument' \
        "$TMP/post-merge-output"
fi
rm "$PRE_COMMIT_WT/scripts/post-merge.sh"

# Recreate the old symlink installation, then upgrade from a linked worktree.
# This also proves the installer removes links before writing entry scripts.
ln -sfn ../../scripts/pre-commit.sh "$HOOKS_DIR/pre-commit"
ln -sfn ../../scripts/pre-push.sh "$HOOKS_DIR/pre-push"
install_hooks "$PRE_COMMIT_WT"
install_hooks "$PRE_COMMIT_WT"
if [[ -L "$HOOKS_DIR/pre-commit" || -L "$HOOKS_DIR/pre-push" ]]; then
    fail 'installer must replace old hook symlinks'
fi
if [[ ! -x "$HOOKS_DIR/pre-commit" || ! -x "$HOOKS_DIR/pre-push" ]]; then
    fail 'installed hook entries must be executable'
fi
if [[ "$(resolve_hooks_dir "$PRE_COMMIT_WT")" != "$HOOKS_DIR" ]]; then
    fail 'linked worktree installer must use the shared hooks directory'
fi
if ! cmp -s "$TMP/main-pre-commit.before" "$REPO/scripts/pre-commit.sh" || \
    ! cmp -s "$TMP/main-pre-push.before" "$REPO/scripts/pre-push.sh"; then
    fail 'installer must not write through old symlinks into tracked scripts'
fi

# Confirm the upgraded entries still dispatch to the linked worktrees.
if ! (
    cd "$PRE_COMMIT_WT"
    "$HOOKS_DIR/pre-commit"
) > "$TMP/upgraded-pre-commit-output" 2>&1; then
    fail 'upgraded pre-commit entry must run' "$TMP/upgraded-pre-commit-output"
fi
if ! grep -Fxq 'WORKTREE_PRE_COMMIT_MARKER' "$TMP/upgraded-pre-commit-output"; then
    fail 'upgraded pre-commit entry must run the linked worktree script' \
        "$TMP/upgraded-pre-commit-output"
fi
if ! (
    cd "$PRE_PUSH_WT"
    printf '%s\n' 'refs/heads/upgraded local-sha refs/heads/upgraded remote-sha' | \
        HOOK_ARGS_FILE="$TMP/upgraded-push-args" \
        HOOK_STDIN_FILE="$TMP/upgraded-push-stdin" \
        "$HOOKS_DIR/pre-push" origin "$TMP/origin.git"
) > "$TMP/upgraded-pre-push-output" 2>&1; then
    fail 'upgraded pre-push entry must run' "$TMP/upgraded-pre-push-output"
fi
if ! grep -Fxq 'WORKTREE_PRE_PUSH_MARKER' "$TMP/upgraded-pre-push-output"; then
    fail 'upgraded pre-push entry must run the linked worktree script' \
        "$TMP/upgraded-pre-push-output"
fi

echo 'PASS: hooks resolve scripts from the current worktree and preserve hook inputs/status'
