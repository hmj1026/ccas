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
FLOCK_PATH="$GIT_DIR_PATH/gitnexus-refresh.flock"
LOG_FILE="$GIT_DIR_PATH/gitnexus-refresh.log"

# git exports GIT_DIR and friends to hooks. The analyzer runs git itself and
# must resolve the repository from its working directory.
# shellcheck disable=SC2046
unset $(git rev-parse --local-env-vars)

# The directory is how callers see a refresh. It is not the mutex: a published
# pid can be missing or already dead while analyze is still running, and the
# next hook would start a second one. The process that runs analyze holds a
# non-blocking flock until analyze returns.
if [ -d "$LOCK_DIR" ]; then
    holder="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
        echo "post-merge: GitNexus index refresh already running; skipped." >&2
        exit 0
    fi
    if [ -z "$holder" ] && [ -z "$(find "$LOCK_DIR" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
        echo "post-merge: GitNexus index refresh already running; skipped." >&2
        exit 0
    fi
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "post-merge: python3 not found; index not refreshed." >&2
    exit 0
fi

TOKEN="$(mktemp "$GIT_DIR_PATH/gitnexus-refresh.token.XXXXXX")"
(
    python3 - "$FLOCK_PATH" "$LOCK_DIR" "$TOKEN" "${ANALYZE[@]}" analyze --no-stats --skip-agents-md <<'PY'
import errno
import fcntl
import os
import shutil
import subprocess
import sys

flock_path, lock_dir, token = sys.argv[1:4]
command = sys.argv[4:]
fd = os.open(flock_path, os.O_CREAT | os.O_RDWR, 0o644)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError as error:
    if error.errno not in (errno.EAGAIN, errno.EACCES):
        raise
    with open(token, "w", encoding="utf-8") as handle:
        handle.write("lost\n")
    raise SystemExit(0)

if os.path.isdir(lock_dir):
    shutil.rmtree(lock_dir)
os.makedirs(lock_dir)
with open(os.path.join(lock_dir, "pid"), "w", encoding="utf-8") as handle:
    handle.write(f"{os.getpid()}\n")
with open(token, "w", encoding="utf-8") as handle:
    handle.write("won\n")
try:
    status = subprocess.call(command)
    if status != 0:
        print(f"post-merge: gitnexus analyze exited {status}", file=sys.stderr)
finally:
    shutil.rmtree(lock_dir, ignore_errors=True)
raise SystemExit(0)
PY
) >>"$LOG_FILE" 2>&1 </dev/null &
refresh_pid=$!
outcome=""
tries=0
while [ "$tries" -lt 500 ]; do
    if [ -s "$TOKEN" ]; then
        outcome="$(cat "$TOKEN")"
        break
    fi
    if ! kill -0 "$refresh_pid" 2>/dev/null; then
        break
    fi
    sleep 0.01
    tries=$((tries + 1))
done
rm -f "$TOKEN"
disown 2>/dev/null || true

if [ "$outcome" = "won" ]; then
    echo "post-merge: GitNexus index refresh started in the background (log: $LOG_FILE)"
else
    echo "post-merge: GitNexus index refresh already running; skipped." >&2
fi
exit 0
