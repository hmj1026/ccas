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
LOCK_MUTEX="$GIT_DIR_PATH/gitnexus-refresh.mutex"
LOG_FILE="$GIT_DIR_PATH/gitnexus-refresh.log"

# git exports GIT_DIR and friends to hooks. The analyzer runs git itself and
# must resolve the repository from its working directory. Done before the lock
# is taken so nothing slow sits between taking it and recording its owner.
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

# A pid directory lets tests observe a running refresh. mkdir on LOCK_MUTEX is
# the cross-process mutex; it is taken in the hook process before the refresh
# subprocess starts. A lock directory without a pid belongs to a hook that is
# starting, unless it is over a minute old.
read_lock_holder() {
    cat "$LOCK_DIR/pid" 2>/dev/null || true
}

lock_dir_is_fresh() {
    [ -z "$(find "$LOCK_DIR" -maxdepth 0 -mmin +1 2>/dev/null)" ]
}

mutex_is_fresh() {
    [ -z "$(find "$LOCK_MUTEX" -maxdepth 0 -mmin +1 2>/dev/null)" ]
}

refresh_appears_running() {
    local holder
    if [ -d "$LOCK_DIR" ]; then
        holder="$(read_lock_holder)"
        if [ -n "$holder" ]; then
            kill -0 "$holder" 2>/dev/null
            return
        fi
        lock_dir_is_fresh
        return
    fi
    [ -d "$LOCK_MUTEX" ] || return 1
    holder="$(read_lock_holder)"
    if [ -n "$holder" ]; then
        kill -0 "$holder" 2>/dev/null
        return
    fi
    mutex_is_fresh
}

clear_stale_locks() {
    local holder
    if [ -d "$LOCK_DIR" ]; then
        holder="$(read_lock_holder)"
        if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
            return 0
        fi
        if [ -z "$holder" ] && lock_dir_is_fresh; then
            return 0
        fi
        rm -rf "$LOCK_DIR"
    fi
    if [ -d "$LOCK_MUTEX" ]; then
        holder="$(read_lock_holder)"
        if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
            return 0
        fi
        if [ -z "$holder" ] && mutex_is_fresh; then
            return 0
        fi
        rm -rf "$LOCK_MUTEX"
    fi
}

if refresh_appears_running; then
    echo "post-merge: GitNexus index refresh already running; skipped." >&2
    exit 0
fi
clear_stale_locks

if ! mkdir "$LOCK_MUTEX" 2>/dev/null; then
    echo "post-merge: GitNexus index refresh already running; skipped." >&2
    exit 0
fi

(
    trap 'rm -rf "$LOCK_MUTEX" "$LOCK_DIR"' EXIT
    mkdir "$LOCK_DIR"
    : > "$LOCK_DIR/ready"
    "${ANALYZE[@]}" analyze --no-stats --skip-agents-md
    status=$?
    if [ "$status" -ne 0 ]; then
        echo "post-merge: gitnexus analyze exited $status"
    fi
) >"$LOG_FILE" 2>&1 < /dev/null &
refresh_pid=$!
tries=0
while [ ! -e "$LOCK_DIR/ready" ] && [ "$tries" -lt 100 ]; do
    if ! kill -0 "$refresh_pid" 2>/dev/null; then
        break
    fi
    sleep 0.01
    tries=$((tries + 1))
done
if [ -e "$LOCK_DIR/ready" ]; then
    printf '%s\n' "$refresh_pid" > "$LOCK_DIR/pid"
    rm -f "$LOCK_DIR/ready"
elif ! kill -0 "$refresh_pid" 2>/dev/null; then
    # The worker exited before the hook could publish its pid.
    rm -rf "$LOCK_MUTEX" "$LOCK_DIR"
fi
disown 2>/dev/null || true

echo "post-merge: GitNexus index refresh started in the background (log: $LOG_FILE)"
exit 0
