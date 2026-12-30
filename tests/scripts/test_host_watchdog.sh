#!/usr/bin/env bash
# requires-backend-env
# Integration tests for scripts/host-services.sh watchdog-start/status/stop
# against the real backend virtualenv Python. Never touches any .env file.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="${ROOT_DIR}/scripts/host-services.sh"

TMP_ROOT="$(mktemp -d)"
STATE_HOME="${TMP_ROOT}/state"
HEARTBEAT="${TMP_ROOT}/heartbeat"
WD_STATE="${TMP_ROOT}/watchdog-state.json"
PIDFILE="${STATE_HOME}/ccas/watchdog/watchdog.pid"
mkdir -p "$STATE_HOME"
touch "$HEARTBEAT"

GREEN='\033[0;32m'
RED='\033[0;31m'
NC='\033[0m'

pass() {
  printf "${GREEN}[PASS]${NC} %s\n" "$1"
}

fail() {
  printf "${RED}[FAIL]${NC} %s\n" "$1" >&2
  exit 1
}

assert_contains() {
  local haystack="$1"
  local needle="$2"
  [[ "$haystack" == *"$needle"* ]] || fail "missing '${needle}'; output=${haystack}"
}

assert_not_contains() {
  local haystack="$1"
  local needle="$2"
  [[ "$haystack" != *"$needle"* ]] || fail "unexpected '${needle}'; output=${haystack}"
}

list_loop_pids() {
  # Pass search terms via env so awk never matches its own argv in ps output.
  # -ww prevents Linux ps from truncating long args at 80 columns without a tty.
  ps -ww -eo pid=,args= 2>/dev/null \
    | NEEDLE="$WD_STATE" TARGET="ccas.tools.host_watchdog" \
      awk 'index($0, ENVIRON["TARGET"]) && index($0, ENVIRON["NEEDLE"]) { print $1 }'
}

kill_all_test_loops() {
  local pids pid
  pids="$(list_loop_pids || true)"
  for pid in $pids; do
    kill -9 "$pid" 2>/dev/null || true
  done
  if [[ -f "$PIDFILE" ]]; then
    pid="$(cat "$PIDFILE" 2>/dev/null || true)"
    if [[ "$pid" =~ ^[0-9]+$ ]]; then
      kill -9 "$pid" 2>/dev/null || true
    fi
  fi
}

cleanup() {
  kill_all_test_loops
  rm -rf "$TMP_ROOT"
}
trap cleanup EXIT

wd_env() {
  env \
    XDG_STATE_HOME="$STATE_HOME" \
    API_TOKEN="test-token" \
    TELEGRAM_BOT_TOKEN="" \
    TELEGRAM_CHAT_ID="" \
    SCHEDULER_HEARTBEAT_PATH="$HEARTBEAT" \
    bash "$SCRIPT" "$@"
}

LAST_OUT=""
LAST_RC=0
run_wd() {
  set +e
  LAST_OUT="$(wd_env "$@" 2>&1)"
  LAST_RC=$?
  set -e
}

wait_gone() {
  local pid="$1"
  local _
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.1
  done
  return 1
}

count_live_loops() {
  local pids
  pids="$(list_loop_pids || true)"
  if [[ -z "$pids" ]]; then
    printf '0\n'
  else
    printf '%s\n' "$pids" | awk 'NF { count++ } END { print count + 0 }'
  fi
}

# 1. Bad options exit 1 with log output and leave no pidfile.
run_wd watchdog-start --state-file "$WD_STATE" --interval 5
[[ "$LAST_RC" == 1 ]] || fail "expected rc 1 for bad options, got $LAST_RC: $LAST_OUT"
assert_contains "$LAST_OUT" "must be >= 10"
[[ ! -e "$PIDFILE" ]] || fail "pidfile should not exist after failed watchdog-start"
pass 'watchdog-start exits 1 and leaves no pidfile when loop dies on bad options'

# 2. Start writes Python's own PID directly (not uv), status finds it, stop ends it.
run_wd watchdog-start --state-file "$WD_STATE" --checks scheduler --interval 30
[[ "$LAST_RC" == 0 ]] || fail "expected rc 0 for watchdog-start, got $LAST_RC: $LAST_OUT"
[[ -f "$PIDFILE" ]] || fail "missing pidfile after watchdog-start"
loop_pid="$(cat "$PIDFILE")"
[[ "$loop_pid" =~ ^[0-9]+$ ]] || fail "invalid pid in pidfile: $loop_pid"
# -ww prevents Linux ps from truncating long args at 80 columns without a tty.
loop_args="$(ps -ww -p "$loop_pid" -o args= 2>/dev/null || true)"
assert_contains "$loop_args" "ccas.tools.host_watchdog"
assert_not_contains "$loop_args" "uv run"
run_wd watchdog-status
[[ "$LAST_RC" == 0 ]] || fail "expected rc 0 for watchdog-status, got $LAST_RC: $LAST_OUT"
assert_contains "$LAST_OUT" "watchdog running (pid ${loop_pid})"
# A second start while running reports already running and exits 0.
run_wd watchdog-start --state-file "$WD_STATE" --checks scheduler --interval 30
[[ "$LAST_RC" == 0 ]] || fail "expected rc 0 for second watchdog-start, got $LAST_RC: $LAST_OUT"
assert_contains "$LAST_OUT" "watchdog already running (pid ${loop_pid})"
[[ "$(count_live_loops)" == 1 ]] || fail "expected exactly 1 live loop after second start"
# Stop really ends the process and removes the pidfile.
run_wd watchdog-stop
[[ "$LAST_RC" == 0 ]] || fail "expected rc 0 for watchdog-stop, got $LAST_RC: $LAST_OUT"
wait_gone "$loop_pid" || fail "loop pid $loop_pid still alive after watchdog-stop"
[[ ! -e "$PIDFILE" ]] || fail "pidfile should be removed after watchdog-stop"
pass 'watchdog-start writes Python PID directly, status finds it, and stop ends it'

# 3. Concurrent starts leave exactly one live loop process and status finds it.
wd_out1="${TMP_ROOT}/wd1.out"
wd_out2="${TMP_ROOT}/wd2.out"
wd_env watchdog-start --state-file "$WD_STATE" --checks scheduler --interval 30 >"$wd_out1" 2>&1 &
p1=$!
wd_env watchdog-start --state-file "$WD_STATE" --checks scheduler --interval 30 >"$wd_out2" 2>&1 &
p2=$!
rc1=0; wait "$p1" || rc1=$?
rc2=0; wait "$p2" || rc2=$?
[[ "$rc1" == 0 && "$rc2" == 0 ]] \
  || fail "expected both concurrent starts to exit 0 (rc1=$rc1 rc2=$rc2): $(cat "$wd_out1") | $(cat "$wd_out2")"
live_count="$(count_live_loops)"
[[ "$live_count" == 1 ]] || fail "expected exactly 1 live loop after concurrent start, got $live_count"
run_wd watchdog-status
[[ "$LAST_RC" == 0 ]] || fail "expected rc 0 for watchdog-status after concurrent start, got $LAST_RC: $LAST_OUT"
concurrent_pid="$(cat "$PIDFILE")"
assert_contains "$LAST_OUT" "watchdog running (pid ${concurrent_pid})"
pass 'concurrent watchdog-start leaves exactly one live loop and status finds it'

# 4. SIGKILL leaves a stale pidfile; status reports not running and a new start succeeds.
kill -9 "$concurrent_pid"
wait_gone "$concurrent_pid" || fail "pid $concurrent_pid survived SIGKILL"
run_wd watchdog-status
[[ "$LAST_RC" == 1 ]] || fail "expected rc 1 for watchdog-status after SIGKILL, got $LAST_RC: $LAST_OUT"
assert_contains "$LAST_OUT" "watchdog is not running"
run_wd watchdog-start --state-file "$WD_STATE" --checks scheduler --interval 30
[[ "$LAST_RC" == 0 ]] || fail "expected rc 0 for restart after SIGKILL, got $LAST_RC: $LAST_OUT"
restarted_pid="$(cat "$PIDFILE")"
[[ "$restarted_pid" =~ ^[0-9]+$ && "$restarted_pid" != "$concurrent_pid" ]] \
  || fail "expected a new live pid after restart, got '$restarted_pid' (old '$concurrent_pid')"
run_wd watchdog-status
[[ "$LAST_RC" == 0 ]] || fail "expected rc 0 for watchdog-status after restart, got $LAST_RC: $LAST_OUT"
[[ "$(count_live_loops)" == 1 ]] || fail "expected exactly 1 live loop after restart"
run_wd watchdog-stop
[[ "$LAST_RC" == 0 ]] || fail "expected rc 0 for final watchdog-stop, got $LAST_RC: $LAST_OUT"
wait_gone "$restarted_pid" || fail "restarted pid $restarted_pid still alive after stop"
pass 'watchdog-status handles SIGKILL and a new start succeeds'

printf "\n${GREEN}All host-watchdog shell tests passed.${NC}\n"
