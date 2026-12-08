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

if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    holder="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
        echo "post-merge: GitNexus index refresh already running (pid $holder); skipped." >&2
        exit 0
    fi
    # The process that took the lock is gone; take it over.
    rm -rf "$LOCK_DIR"
    mkdir "$LOCK_DIR" 2>/dev/null || exit 0
fi

# git exports GIT_DIR and friends to hooks. The analyzer runs git itself and
# must resolve the repository from its working directory.
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

(
    # $BASHPID needs bash 4; macOS ships 3.2. A child's $PPID is this subshell.
    sh -c 'echo "$PPID"' > "$LOCK_DIR/pid"
    trap 'rm -rf "$LOCK_DIR"' EXIT
    "${ANALYZE[@]}" analyze --no-stats --skip-agents-md
    status=$?
    if [ "$status" -ne 0 ]; then
        echo "post-merge: gitnexus analyze exited $status"
    fi
) > "$LOG_FILE" 2>&1 < /dev/null &
disown 2>/dev/null || true

echo "post-merge: GitNexus index refresh started in the background (log: $LOG_FILE)"
exit 0
