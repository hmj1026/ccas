#!/usr/bin/env bash
# post-merge hook: refresh the GitNexus index after a merge or pull.
#
# The GitNexus MCP server reads the index of the main checkout. When that index
# lags behind HEAD, impact analysis and change detection answer for old code.
# This hook starts `gitnexus analyze` in the background so the merge returns at
# once. It never fails: a merge has already happened when it runs.
#
# Skipped when: REFRESH_GITNEXUS=0, the checkout is a linked worktree, the
# repository has no .gitnexus index yet, gitnexus is not installed, or a
# refresh is already running.
set -u

if [ "${REFRESH_GITNEXUS:-1}" = "0" ]; then
    exit 0
fi

REPO_ROOT="$(git rev-parse --show-toplevel 2>/dev/null)" || exit 0
cd "$REPO_ROOT" || exit 0
REPO_ROOT="$(pwd -P)"

absolute_git_path() {
    local path
    path="$(git rev-parse "$@" 2>/dev/null)" || return 1
    case "$path" in
        /*) ;;
        *) path="$REPO_ROOT/$path" ;;
    esac
    (cd "$path" 2>/dev/null && pwd -P)
}

GIT_DIR_PATH="$(absolute_git_path --git-dir)" || exit 0
COMMON_DIR_PATH="$(absolute_git_path --git-common-dir)" || exit 0
if [ "$GIT_DIR_PATH" != "$COMMON_DIR_PATH" ]; then
    # Linked worktree: the index belongs to the main checkout.
    exit 0
fi

if [ ! -d "$REPO_ROOT/.gitnexus" ]; then
    exit 0
fi

if command -v gitnexus >/dev/null 2>&1; then
    ANALYZE=(gitnexus)
elif command -v npx >/dev/null 2>&1 && npx --no-install gitnexus --version >/dev/null 2>&1; then
    ANALYZE=(npx --no-install gitnexus)
else
    echo "post-merge: gitnexus not found; index not refreshed. Run 'npx gitnexus analyze --no-stats --skip-agents-md' when it is installed." >&2
    exit 0
fi

LOCK_DIR="$GIT_DIR_PATH/gitnexus-refresh.lock"
LOG_FILE="$GIT_DIR_PATH/gitnexus-refresh.log"

# git exports GIT_DIR and friends to hooks. The analyzer runs git itself and
# must resolve the repository from its working directory. Done before the lock
# is taken so nothing slow sits between taking it and recording its owner.
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

# The lock is a directory (mkdir is atomic) holding the pid of the background
# refresh. A lock without a pid belongs to a hook that is starting right now,
# unless it is over a minute old. A lock is stale when its pid is dead; it is
# taken over by renaming it away, which only one contender can do.
record_lock_owner() {
    printf '%s\n' "$1" > "$LOCK_DIR/pid" 2>/dev/null || return 1
}

acquire_lock() {
    local holder stale
    if mkdir "$LOCK_DIR" 2>/dev/null; then
        record_lock_owner $$
        return 0
    fi
    holder="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -n "$holder" ]; then
        if kill -0 "$holder" 2>/dev/null; then
            return 1
        fi
    elif [ -z "$(find "$LOCK_DIR" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
        return 1
    fi
    stale="$LOCK_DIR.stale.$$"
    mv "$LOCK_DIR" "$stale" 2>/dev/null || return 1
    rm -rf "$stale"
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
        return 1
    fi
    record_lock_owner $$
}

if ! acquire_lock; then
    echo "post-merge: GitNexus index refresh already running; skipped." >&2
    exit 0
fi

(
    trap 'rm -rf "$LOCK_DIR"' EXIT
    "${ANALYZE[@]}" analyze --no-stats --skip-agents-md
    status=$?
    if [ "$status" -ne 0 ]; then
        echo "post-merge: gitnexus analyze exited $status"
    fi
) > "$LOG_FILE" 2>&1 < /dev/null &
# Hand the lock to the background subshell; it removes the lock on exit.
record_lock_owner "$!" 2>/dev/null || true
disown 2>/dev/null || true

echo "post-merge: GitNexus index refresh started in the background (log: $LOG_FILE)"
exit 0
