#!/usr/bin/env bash
# Contract tests for scripts/host-services.sh.
#
# The suite exercises the public command seam with dry-run selection and fake
# supervisor/uv boundary commands. It never starts a real service manager.

set -euo pipefail

REAL_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TMP_ROOT="$(mktemp -d)"

# The scripts derive every path from their own location. Run copies in a
# throwaway root so the suite never writes the checkout's real .env (#346).
ROOT_DIR="${TMP_ROOT}/repo"
SCRIPT="${ROOT_DIR}/scripts/host-services.sh"
RUNNER="${ROOT_DIR}/scripts/host-service-runner.sh"
mkdir -p "${ROOT_DIR}/scripts" "${ROOT_DIR}/deploy" "${ROOT_DIR}/backend/src/ccas"
cp "${REAL_ROOT}/scripts/host-services.sh" "${REAL_ROOT}/scripts/host-service-runner.sh" "${ROOT_DIR}/scripts/"
cp -R "${REAL_ROOT}/deploy/host-services" "${ROOT_DIR}/deploy/host-services"
cp "${REAL_ROOT}/backend/src/ccas/__init__.py" "${ROOT_DIR}/backend/src/ccas/__init__.py"

FAKE_BIN="${TMP_ROOT}/bin"
FAKE_HOME="${TMP_ROOT}/home"
STATE_DIR="${TMP_ROOT}/state"
FAKE_LOG="${TMP_ROOT}/commands.log"
FAKE_DAEMON="${TMP_ROOT}/supervisord.alive"
mkdir -p "$FAKE_BIN" "$FAKE_HOME" "$STATE_DIR"

# Identity of the checkout's .env (inode, size, mtime), or "absent". Never its content.
# A symlink is reported with its target: writes go through the link.
real_env_state() {
  if [[ -e "${REAL_ROOT}/.env" || -L "${REAL_ROOT}/.env" ]]; then
    ls -lid "${REAL_ROOT}/.env"
    ls -lidL "${REAL_ROOT}/.env" 2>/dev/null || true
  else
    printf 'absent\n'
  fi
}
REAL_ENV_BEFORE="$(real_env_state)"

cleanup() {
  rm -rf "$TMP_ROOT"
}
trap cleanup EXIT

cat > "${FAKE_BIN}/uname" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "${FAKE_UNAME:-Linux}"
EOF

cat > "${FAKE_BIN}/systemctl" <<'EOF'
#!/usr/bin/env bash
printf 'systemctl %s\n' "$*" >> "${FAKE_LOG:?}"
if [[ "${FAKE_SYSTEMD_AVAILABLE:-0}" == 1 && "$*" == *"show-environment"* ]]; then
  exit 0
fi
exit 1
EOF

cat > "${FAKE_BIN}/redis-cli" <<'EOF'
#!/usr/bin/env bash
if [[ "${FAKE_REDIS_DOWN:-0}" == 1 ]]; then
  exit 1
fi
if [[ -n "${FAKE_REDIS_STATE_FILE:-}" && ! -e "$FAKE_REDIS_STATE_FILE" ]]; then exit 1; fi
if [[ -n "${FAKE_REDIS_PING_COUNT_FILE:-}" ]]; then
  count=0
  if [[ -f "$FAKE_REDIS_PING_COUNT_FILE" ]]; then
    count="$(cat "$FAKE_REDIS_PING_COUNT_FILE")"
  fi
  count=$((count + 1))
  printf '%s\n' "$count" > "$FAKE_REDIS_PING_COUNT_FILE"
  if [[ "$count" -lt "${FAKE_REDIS_ALIVE_AFTER:-1}" ]]; then
    exit 1
  fi
fi
printf 'PONG\n'
EOF

cat > "${FAKE_BIN}/curl" <<'EOF'
#!/usr/bin/env bash
url=""
for arg in "$@"; do
  case "$arg" in
    http*) url="$arg" ;;
  esac
done
printf 'curl %s\n' "$url" >> "${FAKE_LOG:?}"
if [[ "$url" == *"/mcp"* ]]; then
  printf '%s' "${FAKE_MCP_CURL_CODE:-401}"
else
  printf '%s' "${FAKE_CURL_CODE:-200}"
fi
EOF

cat > "${FAKE_BIN}/launchctl" <<'EOF'
#!/usr/bin/env bash
printf 'launchctl %s\n' "$*" >> "${FAKE_LOG:?}"
exit 0
EOF

cat > "${FAKE_BIN}/uv" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

printf 'uv %s\n' "$*" >> "${FAKE_LOG:?}"
printf 'cwd %s\n' "$PWD" >> "${FAKE_LOG:?}"
if [[ -n "${FAKE_UV_FAIL_ON:-}" && "$*" == *"${FAKE_UV_FAIL_ON}"* ]]; then
  printf 'fake uv: simulated failure for %s\n' "$*" >&2
  exit 1
fi

args=("$@")
command_index=-1
for i in "${!args[@]}"; do
  if [[ "${args[$i]}" == "--no-sync" ]]; then
    command_index=$((i + 1))
    break
  fi
done

if [[ "$command_index" -lt 0 ]]; then
  exit 0
fi

command_name="${args[$command_index]:-}"
case "$command_name" in
  python)
    if [[ "$*" == *"import supervisor"* ]]; then
      [[ "${FAKE_SUPERVISOR_MISSING:-}" != 1 ]] || exit 1
      exit 0
    fi
    if [[ "$*" == *"redis_url"* ]]; then
      echo "${FAKE_REDIS_URL:-redis://localhost:6379/0}"
      exit 0
    fi
    if [[ "$*" == *"api_port"* ]]; then
      printf '%s\n' "${FAKE_API_PORT:-8000}"
      exit 0
    fi
    if [[ "$*" == *"mcp_http_port"* ]]; then
      printf '8001\n'
      exit 0
    fi
    if [[ "$*" == *"scheduler_heartbeat_path"* ]]; then
      printf '%s\n' "${FAKE_HEARTBEAT:?}"
      exit 0
    fi
    ;;
  rq)
    if [[ -n "${FAKE_RQ_COUNT_FILE:-}" ]]; then
      count=0
      if [[ -f "$FAKE_RQ_COUNT_FILE" ]]; then
        count="$(cat "$FAKE_RQ_COUNT_FILE")"
      fi
      count=$((count + 1))
      printf '%s\n' "$count" > "$FAKE_RQ_COUNT_FILE"
      if [[ "$count" -le "${FAKE_RQ_FAIL_UNTIL:-0}" ]]; then
        printf 'fake rq: simulated failure on attempt %s\n' "$count" >&2
        exit 1
      fi
    fi
    exit 0
    ;;
  supervisord)
    : > "${FAKE_DAEMON:?}"
    exit 0
    ;;
  supervisorctl)
    control_args=("${args[@]:$((command_index + 1))}")
    operation=""
    service=""
    skip_next=0
    for arg in "${control_args[@]}"; do
      if [[ "$skip_next" == 1 ]]; then
        skip_next=0
        continue
      fi
      if [[ "$arg" == "-c" ]]; then
        skip_next=1
        continue
      fi
      if [[ -z "$operation" ]]; then
        operation="$arg"
      elif [[ -z "$service" ]]; then
        service="$arg"
      fi
    done
    case "$operation" in
      pid)
        [[ -e "${FAKE_DAEMON:?}" ]] || exit 1
        printf '123\n'
        ;;
      status)
        [[ -e "${FAKE_DAEMON:?}" ]] || exit 1
        printf '%s  %s   pid 123, uptime 0:01:00\n' "$service" "${FAKE_SERVICE_STATE:-RUNNING}"
        ;;
      start)
        if [[ "$service" == ccas-redis && -n "${FAKE_REDIS_STATE_FILE:-}" && "${FAKE_REDIS_START_FAILS:-}" != 1 ]]; then
          touch "$FAKE_REDIS_STATE_FILE"
        fi
        ;;
      reread|update|stop|restart)
        ;;
      *)
        exit 1
        ;;
    esac
    exit 0
    ;;
  *)
    exit 0
    ;;
esac

exit 0
EOF

BIN_REDIS_SERVER="$TMP_ROOT/bin-redis-server"
BIN_TESSERACT="$TMP_ROOT/bin-tesseract"
BIN_APT="$TMP_ROOT/bin-apt"
mkdir -p "$BIN_REDIS_SERVER" "$BIN_TESSERACT" "$BIN_APT"
printf '#!/bin/bash\nexit 0\n' > "$BIN_REDIS_SERVER/redis-server"
cp "$BIN_REDIS_SERVER/redis-server" "$BIN_TESSERACT/tesseract"
printf '#!/bin/bash\necho "apt-get $*" >> "$FAKE_LOG"\n' > "$BIN_APT/apt-get"
cat > "$FAKE_BIN/ps" <<'EOF'
#!/usr/bin/env bash
wide=0
if [[ " $* " == *" -ww "* ]]; then
  wide=1
fi
emit() {
  if [[ "$wide" == 1 ]]; then
    printf '%s\n' "$1"
  else
    # Mimic Linux ps truncating output to 80 columns without -ww.
    printf '%.80s\n' "$1"
  fi
}
if [[ " $* " == *" -p "* ]]; then
  [[ -n "${FAKE_PS_P_ARGS:-}" ]] || exit 1
  emit "$FAKE_PS_P_ARGS"
else
  [[ "${FAKE_PS_FAIL:-0}" != 1 ]] || exit 1
  emit "${FAKE_PS_LIST:-}"
fi
EOF
chmod +x "$BIN_REDIS_SERVER"/* "$BIN_TESSERACT"/* "$BIN_APT"/* "${FAKE_BIN}"/*

export FAKE_UNAME=Linux
export FAKE_SYSTEMD_AVAILABLE=0
export FAKE_CURL_CODE=200
export FAKE_MCP_CURL_CODE=401
export FAKE_REDIS_DOWN=0
export FAKE_HEARTBEAT="${TMP_ROOT}/heartbeat"
export FAKE_LOG FAKE_DAEMON
: > "$FAKE_LOG"

GREEN='\033[0;32m'
RED='\033[0;31m'
NC='\033[0m'

pass() { printf "${GREEN}[PASS]${NC} %s\n" "$1"; }
fail() { printf "${RED}[FAIL]${NC} %s\n" "$1" >&2; exit 1; }

LAST_OUT=""
LAST_RC=0
run_capture() {
  set +e
  LAST_OUT="$(env \
    HOME="$FAKE_HOME" \
    XDG_STATE_HOME="$STATE_DIR" \
    PATH="${FAKE_BIN}:/usr/bin:/bin" \
    "$@" 2>&1)"
  LAST_RC=$?
  set -e
}

assert_contains() {
  local haystack="$1"
  local needle="$2"
  printf '%s' "$haystack" | grep -Fq "$needle" \
    || fail "missing '$needle'; output=$haystack"
}

assert_not_contains() {
  local haystack="$1"
  local needle="$2"
  if printf '%s' "$haystack" | grep -Fq "$needle"; then
    fail "unexpected '$needle'; output=$haystack"
  fi
}

# Automatic driver selection is observable without uv or a service manager.
FAKE_SYSTEMD_AVAILABLE=1
run_capture env CCAS_HOST_SERVICES_DRY_RUN=1 bash "$SCRIPT" --driver=systemd install
assert_contains "$LAST_OUT" 'driver=systemd'
assert_contains "$LAST_OUT" 'targets=worker scheduler'
pass 'explicit systemd override resolves worker/scheduler'

FAKE_SYSTEMD_AVAILABLE=1
run_capture env CCAS_HOST_SERVICES_DRY_RUN=1 bash "$SCRIPT" install
assert_contains "$LAST_OUT" 'driver=systemd'
pass 'Linux systemd user bus is preferred automatically'

FAKE_SYSTEMD_AVAILABLE=0
run_capture env CCAS_HOST_SERVICES_DRY_RUN=1 bash "$SCRIPT" install
assert_contains "$LAST_OUT" 'driver=supervisord'
assert_contains "$LAST_OUT" 'targets=worker scheduler api mcp-http'
pass 'Linux falls back to supervisord and exposes api'

FAKE_UNAME=Darwin
run_capture env CCAS_HOST_SERVICES_DRY_RUN=1 bash "$SCRIPT" install
assert_contains "$LAST_OUT" 'driver=launchd'
assert_contains "$LAST_OUT" 'targets=worker scheduler'
pass 'macOS selects launchd automatically'

FAKE_UNAME=Linux
run_capture env CCAS_HOST_SERVICE_DRIVER=launchd CCAS_HOST_SERVICES_DRY_RUN=1 bash "$SCRIPT" status all
assert_contains "$LAST_OUT" 'driver=launchd'
assert_contains "$LAST_OUT" 'targets=worker scheduler'
pass 'environment override is honored'

run_capture env CCAS_HOST_SERVICE_DRIVER=launchd CCAS_HOST_SERVICES_DRY_RUN=1 \
  bash "$SCRIPT" --driver=supervisord status all
assert_contains "$LAST_OUT" 'driver=supervisord'
assert_contains "$LAST_OUT" 'targets=worker scheduler api mcp-http'
pass 'CLI driver override has higher priority than environment'

: > "$FAKE_LOG"
run_capture bash "$SCRIPT" --driver=systemd status api
[[ "$LAST_RC" -ne 0 ]] || fail 'systemd api mismatch should fail'
assert_contains "$LAST_OUT" 'api is only supported by supervisord'
assert_not_contains "$(cat "$FAKE_LOG")" 'systemctl --user'
pass 'unsupported api target fails before manager commands'

# Prepare the minimum host environment for supervisord lifecycle commands.
printf 'API_TOKEN=test-token\nREDIS_URL=redis://localhost:6379/0\n' > "${ROOT_DIR}/.env"
[[ "$(real_env_state)" == "$REAL_ENV_BEFORE" ]] || fail 'the suite touched the real .env'
FAKE_CURL_CODE=200
run_capture bash "$SCRIPT" --driver=supervisord status worker
[[ "$LAST_RC" -ne 0 ]] || fail 'status without a supervisord daemon should fail'
assert_contains "$LAST_OUT" 'supervisord is not running; run install first'
pass 'supervisord status requires an existing daemon'

run_capture bash "$SCRIPT" --driver=supervisord install worker
[[ "$LAST_RC" == 0 ]] || fail "supervisord worker install failed: $LAST_OUT"
WORKER_CONF="${STATE_DIR}/supervisord/conf.d/ccas-worker.conf"
[[ -f "$WORKER_CONF" ]] || fail 'worker supervisord config was not rendered'
assert_contains "$(sed -n '1,160p' "$WORKER_CONF")" 'autorestart=true'
assert_contains "$(sed -n '1,160p' "$WORKER_CONF")" 'command="'
assert_contains "$(cat "$FAKE_LOG")" 'supervisorctl -c'
assert_contains "$(cat "$FAKE_LOG")" 'start ccas-worker'
pass 'supervisord install starts daemon and worker'

run_capture bash "$SCRIPT" --driver=supervisord status worker
[[ "$LAST_RC" == 0 ]] || fail "supervisord status failed: $LAST_OUT"
assert_contains "$LAST_OUT" 'ccas-worker  RUNNING'
pass 'supervisord status reports program state'

run_capture bash "$SCRIPT" --driver=supervisord restart worker
[[ "$LAST_RC" == 0 ]] || fail "supervisord restart failed: $LAST_OUT"
assert_contains "$(cat "$FAKE_LOG")" 'restart ccas-worker'
pass 'supervisord restart targets the selected program'

run_capture bash "$SCRIPT" --driver=supervisord install api
[[ "$LAST_RC" == 0 ]] || fail "supervisord api install failed: $LAST_OUT"
API_CONF="${STATE_DIR}/supervisord/conf.d/ccas-api.conf"
[[ -f "$API_CONF" ]] || fail 'api supervisord config was not rendered'
pass 'supervisord api program is installable'

run_capture bash "$SCRIPT" --driver=supervisord smoke api
[[ "$LAST_RC" == 0 ]] || fail "api smoke check failed: $LAST_OUT"
assert_contains "$LAST_OUT" 'smoke check passed'
pass 'api smoke check accepts HTTP 200 readiness'

FAKE_CURL_CODE=503
run_capture bash "$SCRIPT" --driver=supervisord smoke api
[[ "$LAST_RC" -ne 0 ]] || fail 'api readiness 503 should fail smoke check'
assert_contains "$LAST_OUT" 'API readiness check failed (http_code=503)'
pass 'api smoke check reports degraded readiness'

export FAKE_SERVICE_STATE=STOPPED
FAKE_CURL_CODE=200
run_capture bash "$SCRIPT" --driver=supervisord smoke api
[[ "$LAST_RC" -ne 0 ]] || fail 'stopped api should fail smoke check'
assert_contains "$LAST_OUT" 'api is not running'
pass 'is_running parses non-RUNNING supervisor state'
unset FAKE_SERVICE_STATE

run_capture bash "$SCRIPT" --driver=supervisord uninstall worker
[[ "$LAST_RC" == 0 ]] || fail "supervisord uninstall failed: $LAST_OUT"
[[ ! -f "$WORKER_CONF" ]] || fail 'worker supervisord config was not removed'
assert_contains "$(cat "$FAKE_LOG")" 'stop ccas-worker'
pass 'supervisord uninstall stops and removes one program'

: > "$FAKE_LOG"
run_capture env FAKE_RUNNER_PROBE=1 bash "$RUNNER" api "${FAKE_BIN}/uv"
[[ "$LAST_RC" == 0 ]] || fail "api runner failed: $LAST_OUT"
assert_contains "$(cat "$FAKE_LOG")" \
  'uv run --no-sync uvicorn ccas.api.app:create_app --factory --host 127.0.0.1 --port 8000'
pass 'host-service-runner exposes production API command'

: > "$FAKE_LOG"
run_capture env FAKE_RUNNER_PROBE=1 bash "$RUNNER" mcp-http "${FAKE_BIN}/uv"
[[ "$LAST_RC" == 0 ]] || fail "mcp-http runner failed: $LAST_OUT"
assert_contains "$(cat "$FAKE_LOG")" \
  'uv run --no-sync uvicorn ccas.mcp.http:create_http_app --factory --host 127.0.0.1 --port 8001'
pass 'host-service-runner exposes loopback MCP HTTP command'

: > "$FAKE_LOG"
run_capture bash "$SCRIPT" --driver=systemd status mcp-http
[[ "$LAST_RC" -ne 0 ]] || fail 'systemd mcp-http mismatch should fail'
assert_contains "$LAST_OUT" 'mcp-http is only supported by supervisord'
assert_not_contains "$(cat "$FAKE_LOG")" 'systemctl --user'
pass 'unsupported mcp-http target fails before manager commands on systemd'

run_capture env CCAS_HOST_SERVICES_DRY_RUN=1 bash "$SCRIPT" --driver=launchd status mcp-http
[[ "$LAST_RC" -ne 0 ]] || fail 'launchd mcp-http mismatch should fail'
assert_contains "$LAST_OUT" 'mcp-http is only supported by supervisord'
pass 'unsupported mcp-http target fails on launchd'

run_capture bash "$SCRIPT" --driver=supervisord install mcp-http
[[ "$LAST_RC" == 0 ]] || fail "supervisord mcp-http install failed: $LAST_OUT"
MCP_HTTP_CONF="${STATE_DIR}/supervisord/conf.d/ccas-mcp-http.conf"
[[ -f "$MCP_HTTP_CONF" ]] || fail 'mcp-http supervisord config was not rendered'
assert_not_contains "$(sed -n '1,160p' "$MCP_HTTP_CONF")" 'ccas-mcp '
pass 'supervisord mcp-http program is installable without stdio ccas-mcp'

: > "$FAKE_LOG"
run_capture env FAKE_API_PORT=8123 bash "$SCRIPT" --driver=supervisord smoke api
[[ "$LAST_RC" == 0 ]] || fail "custom-port api smoke check failed: $LAST_OUT"
assert_contains "$(cat "$FAKE_LOG")" 'curl http://127.0.0.1:8123/health/ready'
pass 'api smoke check honors configured api_port'

: > "$FAKE_LOG"
run_capture env FAKE_API_PORT=8123 FAKE_RUNNER_PROBE=1 bash "$RUNNER" api "${FAKE_BIN}/uv"
[[ "$LAST_RC" == 0 ]] || fail "custom-port api runner failed: $LAST_OUT"
assert_contains "$(cat "$FAKE_LOG")" \
  'uv run --no-sync uvicorn ccas.api.app:create_app --factory --host 127.0.0.1 --port 8123'
pass 'host-service-runner honors configured api_port'

FAKE_MCP_CURL_CODE=401
: > "$FAKE_LOG"
run_capture bash "$SCRIPT" --driver=supervisord smoke mcp-http
[[ "$LAST_RC" == 0 ]] || fail "mcp-http smoke check failed: $LAST_OUT"
assert_contains "$LAST_OUT" 'smoke check passed'
assert_not_contains "$(cat "$FAKE_LOG")" 'redis_url'
assert_not_contains "$(cat "$FAKE_LOG")" 'scheduler_heartbeat_path'
pass 'mcp-http smoke check accepts HTTP 401 without querying redis_url or heartbeat_path'

FAKE_MCP_CURL_CODE=200
run_capture bash "$SCRIPT" --driver=supervisord smoke mcp-http
[[ "$LAST_RC" -ne 0 ]] || fail 'mcp-http open endpoint should fail smoke check'
assert_contains "$LAST_OUT" 'MCP HTTP auth check failed'
pass 'mcp-http smoke check reports missing 401'
FAKE_MCP_CURL_CODE=401

export FAKE_REDIS_DOWN=1
run_capture bash "$SCRIPT" --driver=supervisord install mcp-http
[[ "$LAST_RC" == 0 ]] || fail "mcp-http-only install should skip Redis: $LAST_OUT"
pass 'mcp-http-only install succeeds when Redis is down'

run_capture bash "$SCRIPT" --driver=supervisord install worker
[[ "$LAST_RC" -ne 0 ]] || fail 'worker install should still require Redis'
assert_contains "$LAST_OUT" 'Redis did not answer PONG'
pass 'worker install still health-checks host Redis'
unset FAKE_REDIS_DOWN

# bootstrap: seeds bank configs, categories and bank settings in the Docker
# entrypoint's order, from backend/, without a service manager.
BOOT_BANKS='uv run python -m ccas.tools.bank_configs --apply'
BOOT_CATS='uv run python -m ccas.tools.categories --apply'
BOOT_SETTINGS='uv run python -m ccas.tools.seed_bank_settings'

boot_commands() {
  grep -E '^uv run python -m ccas\.tools\.' "$FAKE_LOG" || true
}

: > "$FAKE_LOG"
run_capture bash "$SCRIPT" bootstrap
[[ "$LAST_RC" == 0 ]] || fail "bootstrap failed: $LAST_OUT"
EXPECTED_ORDER="${BOOT_BANKS}
${BOOT_CATS}
${BOOT_SETTINGS}"
[[ "$(boot_commands)" == "$EXPECTED_ORDER" ]] \
  || fail "bootstrap commands out of order or missing: $(boot_commands)"
assert_contains "$(cat "$FAKE_LOG")" "cwd ${ROOT_DIR}/backend"
assert_not_contains "$(cat "$FAKE_LOG")" 'alembic'
pass 'bootstrap runs the three seeders in entrypoint order from backend/'

for failing in ccas.tools.bank_configs ccas.tools.categories ccas.tools.seed_bank_settings; do
  : > "$FAKE_LOG"
  run_capture env FAKE_UV_FAIL_ON="$failing" bash "$SCRIPT" bootstrap
  [[ "$LAST_RC" -ne 0 ]] || fail "bootstrap should fail when $failing fails"
  assert_contains "$LAST_OUT" "$failing"
  assert_contains "$LAST_OUT" 'ERROR'
done
: > "$FAKE_LOG"
run_capture env FAKE_UV_FAIL_ON=ccas.tools.bank_configs bash "$SCRIPT" bootstrap
assert_not_contains "$(cat "$FAKE_LOG")" 'ccas.tools.categories'
pass 'bootstrap exits non-zero naming the failing command and stops there'

: > "$FAKE_LOG"
run_capture bash "$SCRIPT" bootstrap
[[ "$LAST_RC" == 0 ]] || fail "second bootstrap run failed: $LAST_OUT"
run_capture bash "$SCRIPT" bootstrap
[[ "$LAST_RC" == 0 ]] || fail "third bootstrap run failed: $LAST_OUT"
pass 'bootstrap can be run repeatedly'

run_capture bash "$SCRIPT" bootstrap all
[[ "$LAST_RC" -ne 0 ]] || fail 'bootstrap should reject a service argument'
run_capture bash "$SCRIPT" --help
assert_contains "$LAST_OUT" 'bootstrap'
pass 'bootstrap takes no service argument and is listed in usage'

run_capture bash "$SCRIPT" --help
for word in recover with-redis watchdog-check; do assert_contains "$LAST_OUT" "$word"; done
pass 'usage documents recover and the watchdog commands'

SYS_BIN="${TMP_ROOT}/sysbin"
mkdir -p "$SYS_BIN"
for tool in bash env dirname id sed awk find mkdir chmod cat sleep rm mv grep date tr head tail sort nohup touch; do
  tool_path="$(type -P "$tool")" || fail "test host lacks $tool"
  ln -s "$tool_path" "${SYS_BIN}/${tool}"
done
HERMETIC_PATH="${FAKE_BIN}:${SYS_BIN}"

export FAKE_REDIS_STATE_FILE="$TMP_ROOT/redis.alive"
fresh_host() {
  RECOVER_STATE="$(mktemp -d "$TMP_ROOT/host.XXXXXX")"
  CONF="$RECOVER_STATE/supervisord/conf.d"
  rm -f "$FAKE_DAEMON" "$FAKE_REDIS_STATE_FILE"
  : > "$FAKE_LOG"
  touch "$FAKE_HEARTBEAT"
}
host_run() {
  local expected="$1" path="$2"
  shift 2
  run_capture env PATH="$path" XDG_STATE_HOME="$RECOVER_STATE" CCAS_RECOVER_SMOKE_TIMEOUT=0 \
    CCAS_RECOVER_REDIS_TIMEOUT=0 bash "$SCRIPT" "$@"
  [[ "$LAST_RC" == "$expected" ]] || fail "expected $expected, got $LAST_RC: $LAST_OUT"
}
safe_log() {
  for word in alembic 'uv sync' ccas.tools. sudo apt-get; do
    assert_not_contains "$(cat "$FAKE_LOG")" "$word"
  done
}

fresh_host
host_run 2 "$HERMETIC_PATH" --driver=supervisord install worker --with-redis
[[ "$LAST_OUT" == *"--with-redis is only valid with recover"* ]] || fail "$LAST_OUT"
FAKE_REDIS_DOWN=1 host_run 1 "$HERMETIC_PATH" --driver=supervisord install worker
assert_contains "$LAST_OUT" "Redis did not answer PONG; start the host Redis service"
[[ ! -e "$CONF/ccas-redis.conf" ]] || fail "unexpected Redis config"
assert_not_contains "$(cat "$FAKE_LOG")" ccas-redis
pass '--with-redis is rejected outside recover and install stays unchanged'

fresh_host
FULL_PATH="$HERMETIC_PATH:$BIN_REDIS_SERVER:$BIN_TESSERACT"
recover_all=(--driver=supervisord recover all --with-redis)
cp "$ROOT_DIR/.env" "$TMP_ROOT/before"
mkdir -p "$RECOVER_STATE/ccas/redis"
dump="$RECOVER_STATE/ccas/redis/dump.rdb"
printf sentinel > "$dump"
host_run 0 "$FULL_PATH" "${recover_all[@]}"
[[ "$(printf '%s\n' "$LAST_OUT" | sed -n 's/^==> recover step: //p')" == $'preflight\ndependencies\nredis\nsupervisord\nservices\nsmoke' ]] || fail "$LAST_OUT"
[[ "$LAST_OUT" == *"smoke check passed"*"recover complete"* ]] || fail "$LAST_OUT"
[[ -f "$RECOVER_STATE/supervisord/supervisord.conf" ]] || fail "missing daemon config"
for service in redis worker scheduler api mcp-http; do
  [[ -f "$CONF/ccas-$service.conf" ]] || fail "missing $service config"
done
for option in '--bind 127.0.0.1' '--port 6379' '--protected-mode yes' 'autorestart=true'; do
  grep -Fq -- "$option" "$CONF/ccas-redis.conf" || fail "$option"
done
assert_contains "$(cat "$FAKE_LOG")" "start ccas-redis"
safe_log
pass 'recover rebuilds private Redis, supervisord config and all services, then passes smoke'

: > "$FAKE_LOG"
host_run 0 "$FULL_PATH" "${recover_all[@]}"
assert_not_contains "$(cat "$FAKE_LOG")" "start ccas-redis"
if grep -Fq -- '--no-sync supervisord -c' "$FAKE_LOG"; then fail "second daemon"; fi
assert_contains "$LAST_OUT" "Redis already answers PONG; leaving it as is"
pass 'recover is repeatable without starting a second Redis or supervisord'
safe_log
cmp "$ROOT_DIR/.env" "$TMP_ROOT/before"
printf sentinel | cmp - "$dump"
pass 'recover leaves .env, Redis data and the database alone'

fresh_host
host_run 1 "$FULL_PATH" --driver=supervisord recover
assert_contains "$LAST_OUT" "ERROR: recover step 'redis' failed: Redis did not answer PONG and private Redis is not enabled"
[[ ! -e "$CONF/ccas-redis.conf" && ! -e "$FAKE_DAEMON" ]] || fail "unexpected start"
assert_not_contains "$LAST_OUT" "==> recover step: supervisord"
pass 'recover without --with-redis names the redis step and starts nothing'

fresh_host
host_run 1 "$HERMETIC_PATH:$BIN_APT" "${recover_all[@]}"
assert_contains "$LAST_OUT" "recover step 'redis' failed: redis-server is missing; install it with: sudo apt-get install -y redis-server redis-tools"
assert_contains "$LAST_OUT" "dependency redis-server: MISSING"
safe_log
pass 'recover reports a missing redis-server with an install command'

fresh_host
cp -R "$FAKE_BIN" "$TMP_ROOT/no-cli"
rm "$TMP_ROOT/no-cli/redis-cli"
host_run 1 "$TMP_ROOT/no-cli:$SYS_BIN" "${recover_all[@]}"
assert_contains "$LAST_OUT" "recover step 'dependencies' failed: redis-cli is missing; install it with: install redis-server and redis-cli with your package manager"
pass 'recover reports a missing redis-cli in the dependencies step'

fresh_host
host_run 0 "$HERMETIC_PATH:$BIN_REDIS_SERVER" "${recover_all[@]}"
assert_contains "$LAST_OUT" "dependency tesseract: MISSING (optional; merchant OCR is skipped without it)"
pass 'recover warns about missing tesseract and continues'

fresh_host
FAKE_REDIS_START_FAILS=1 host_run 1 "$FULL_PATH" "${recover_all[@]}"
assert_contains "$LAST_OUT" "recover step 'redis' failed: private Redis did not answer PONG within 0s"
pass 'recover names the redis step when private Redis never answers'

fresh_host
FAKE_REDIS_URL=redis://:s3cret@localhost:6379/0 host_run 1 "$FULL_PATH" "${recover_all[@]}"
[[ "$LAST_OUT" == *"--with-redis only manages a password-less loopback Redis"* ]] || fail "$LAST_OUT"
assert_not_contains "$LAST_OUT" s3cret
pass 'recover refuses a REDIS_URL it cannot manage without printing it'

fresh_host
FAKE_CURL_CODE=503 host_run 1 "$FULL_PATH" "${recover_all[@]}"
assert_contains "$LAST_OUT" "ERROR: recover step 'smoke' failed: API readiness check failed (http_code=503)"
pass 'recover names the smoke step when a service stays down'

fresh_host
host_run 1 "$FULL_PATH" --driver=systemd recover worker
assert_contains "$LAST_OUT" "recover step 'preflight' failed: recover is only supported by the supervisord driver"
fresh_host
FAKE_SUPERVISOR_MISSING=1 host_run 1 "$FULL_PATH" --driver=supervisord recover all
assert_contains "$LAST_OUT" "uv sync --frozen --extra supervisor"
pass 'recover requires the supervisord driver and its package'

fresh_host
host_run 0 "$FULL_PATH" --driver=supervisord recover mcp-http
assert_contains "$LAST_OUT" "selected services do not need Redis; skipping"
pass 'recover for mcp-http only skips Redis'

fresh_host
rq_count_file="$TMP_ROOT/rq.count"
rm -f "$rq_count_file"
run_capture env PATH="$FULL_PATH" XDG_STATE_HOME="$RECOVER_STATE" \
  CCAS_RECOVER_SMOKE_TIMEOUT=5 CCAS_RECOVER_REDIS_TIMEOUT=0 \
  FAKE_RQ_COUNT_FILE="$rq_count_file" FAKE_RQ_FAIL_UNTIL=2 \
  bash "$SCRIPT" --driver=supervisord recover all --with-redis
[[ "$LAST_RC" == 0 ]] || fail "expected 0, got $LAST_RC: $LAST_OUT"
assert_contains "$LAST_OUT" "smoke check passed"
rq_count="$(cat "$rq_count_file" 2>/dev/null || printf '0')"
((rq_count >= 3)) || fail "expected rq info to be retried (>=3), got $rq_count"
pass 'recover retries smoke when rq info fails first and then succeeds'

fresh_host
ping_count_file="$TMP_ROOT/redis.pings"
rm -f "$ping_count_file"
run_capture env PATH="$FULL_PATH" XDG_STATE_HOME="$RECOVER_STATE" \
  CCAS_RECOVER_SMOKE_TIMEOUT=0 CCAS_RECOVER_REDIS_TIMEOUT=5 \
  FAKE_REDIS_PING_COUNT_FILE="$ping_count_file" FAKE_REDIS_ALIVE_AFTER=2 \
  bash "$SCRIPT" --driver=supervisord recover all --with-redis
[[ "$LAST_RC" == 0 ]] || fail "expected 0, got $LAST_RC: $LAST_OUT"
assert_contains "$LAST_OUT" "private Redis started under supervisord"
ping_count="$(cat "$ping_count_file" 2>/dev/null || printf '0')"
((ping_count >= 2)) || fail "expected Redis poll to retry (>=2), got $ping_count"
pass 'recover polls private Redis until it answers PONG'

fresh_host
host_run 0 "$FULL_PATH" watchdog-check --json
assert_contains "$(cat "$FAKE_LOG")" "python -m ccas.tools.host_watchdog check --json"
FAKE_UV_FAIL_ON=host_watchdog host_run 1 "$FULL_PATH" watchdog-check --json
pass 'watchdog-check forwards its arguments and exit code'

pidfile="$RECOVER_STATE/ccas/watchdog/watchdog.pid"
mkdir -p "$(dirname "$pidfile")"
echo "$$" > "$pidfile"
: > "$FAKE_LOG"
FAKE_PS_P_ARGS='python -m ccas.tools.host_watchdog loop' host_run 0 "$FULL_PATH" watchdog-start
assert_contains "$LAST_OUT" "watchdog already running (pid"
assert_not_contains "$(cat "$FAKE_LOG")" host_watchdog
pass 'watchdog-start does not start a second loop'

long_args="/srv/very/long/deployment/path/to/ccas/releases/2026-12-30/backend/.venv/bin/python -m ccas.tools.host_watchdog loop --pid-file ${pidfile}"
FAKE_PS_P_ARGS="$long_args" host_run 0 "$FULL_PATH" watchdog-status
assert_contains "$LAST_OUT" "watchdog running (pid $$)"
pass 'watchdog-status matches long command lines when ps needs -ww'

for action in status stop; do
  expected_rc=0
  if [[ "$action" == status ]]; then expected_rc=1; fi
  FAKE_PS_P_ARGS='' host_run "$expected_rc" "$FULL_PATH" "watchdog-$action"
  assert_contains "$LAST_OUT" "watchdog is not running"
done
[[ ! -e "$pidfile" ]] || fail "stale pidfile"
kill -0 "$$"
pass 'watchdog-status and watchdog-stop treat a stale pidfile as not running'

no_ps_bin="$TMP_ROOT/no-ps-bin"
rm -rf "$no_ps_bin"
cp -R "$FAKE_BIN" "$no_ps_bin"
rm "$no_ps_bin/ps"
fake_proc="$TMP_ROOT/fake-proc"
rm -rf "$fake_proc"
mkdir -p "${fake_proc}/$$"
printf '/srv/backend/.venv/bin/python\0-m\0ccas.tools.host_watchdog\0loop\0' > "${fake_proc}/$$/cmdline"
echo "$$" > "$pidfile"
CCAS_WATCHDOG_PROC_DIR="$fake_proc" host_run 0 "${no_ps_bin}:${SYS_BIN}" watchdog-status
assert_contains "$LAST_OUT" "watchdog running (pid $$)"
printf 'python\0unrelated.py\0' > "${fake_proc}/$$/cmdline"
CCAS_WATCHDOG_PROC_DIR="$fake_proc" host_run 1 "${no_ps_bin}:${SYS_BIN}" watchdog-status
assert_contains "$LAST_OUT" "watchdog is not running"
pass 'watchdog-status falls back to /proc cmdline when ps is missing'

echo "$$" > "$pidfile"
for action in status stop start; do
  CCAS_WATCHDOG_PROC_DIR="${TMP_ROOT}/no-proc" host_run 1 "${no_ps_bin}:${SYS_BIN}" "watchdog-$action"
  assert_contains "$LAST_OUT" "procps"
  [[ -f "$pidfile" ]] || fail "pidfile was removed when ps and /proc were unavailable during watchdog-$action"
done
pass 'watchdog-status, stop and start fail naming procps and keep pidfile when ps and /proc are unavailable'

# B3: smoke lists stdio MCP processes started before the last upgrade.
version_file="${TMP_ROOT}/version.py"
touch "$version_file"
prepare_smoke_host() {
  fresh_host
  touch "$FAKE_DAEMON" "$FAKE_REDIS_STATE_FILE"
}

prepare_smoke_host
CCAS_VERSION_FILE="$version_file" FAKE_PS_LIST='4242 7200 uv run --directory /x/backend ccas-mcp' \
  host_run 0 "$FULL_PATH" --driver=supervisord smoke all
assert_contains "$LAST_OUT" 'stale stdio MCP process: pid=4242'
assert_contains "$LAST_OUT" 'smoke check passed'
pass 'smoke lists a stdio MCP process that predates the upgrade and still passes'

prepare_smoke_host
long_stdio='4343 7200 /srv/very/long/deployment/path/to/ccas/releases/2026-12-30/backend/.venv/bin/uv run --directory /srv/very/long/deployment/path/to/ccas/releases/2026-12-30/backend ccas-mcp'
CCAS_VERSION_FILE="$version_file" FAKE_PS_LIST="$long_stdio" \
  host_run 0 "$FULL_PATH" --driver=supervisord smoke all
assert_contains "$LAST_OUT" 'stale stdio MCP process: pid=4343'
assert_contains "$LAST_OUT" 'smoke check passed'
pass 'smoke lists a stale stdio MCP process whose command line runs past column 80'

prepare_smoke_host
ps_ignored="$(printf '%s\n' \
  '5001 7200 uv run --directory /x/backend ccas-mcp-http' \
  '5002 7200 uvicorn ccas.mcp.http:create_http_app --factory' \
  '5003 0 uv run --directory /x/backend ccas-mcp')"
CCAS_VERSION_FILE="$version_file" FAKE_PS_LIST="$ps_ignored" \
  host_run 0 "$FULL_PATH" --driver=supervisord smoke all
assert_not_contains "$LAST_OUT" 'stale stdio MCP process'
assert_contains "$LAST_OUT" 'smoke check passed'
old_version_file="${TMP_ROOT}/old_version.py"
touch -t 202001010000 "$old_version_file"
prepare_smoke_host
CCAS_VERSION_FILE="$old_version_file" FAKE_PS_LIST='5004 60 uv run --directory /x/backend ccas-mcp' \
  host_run 0 "$FULL_PATH" --driver=supervisord smoke all
assert_not_contains "$LAST_OUT" 'stale stdio MCP process'
assert_contains "$LAST_OUT" 'smoke check passed'
pass 'smoke does not list ccas-mcp-http or processes started after the upgrade'

prepare_smoke_host
CCAS_VERSION_FILE="$version_file" FAKE_PS_LIST="$$ 7200 uv run --directory /x/backend ccas-mcp" \
  host_run 0 "$FULL_PATH" --driver=supervisord smoke all
kill -0 "$$"
assert_contains "$LAST_OUT" "stale stdio MCP process: pid=$$"
assert_contains "$LAST_OUT" 'smoke check passed'
pass 'smoke never signals the listed process'

prepare_smoke_host
CCAS_VERSION_FILE="$version_file" FAKE_PS_FAIL=1 \
  host_run 0 "$FULL_PATH" --driver=supervisord smoke all
assert_contains "$LAST_OUT" 'stdio MCP process check skipped'
assert_contains "$LAST_OUT" 'smoke check passed'
pass 'smoke skips the stdio check when ps lacks etimes'

prepare_smoke_host
CCAS_VERSION_FILE="$version_file" \
  host_run 0 "${no_ps_bin}:${SYS_BIN}:${BIN_REDIS_SERVER}:${BIN_TESSERACT}" --driver=supervisord smoke all
assert_contains "$LAST_OUT" 'stdio MCP process check skipped: ps is not available'
assert_contains "$LAST_OUT" 'smoke check passed'

fail_find_bin="${TMP_ROOT}/fail-find-bin"
rm -rf "$fail_find_bin"
mkdir -p "$fail_find_bin"
real_find="$(type -P find)"
cat > "${fail_find_bin}/find" <<EOF
#!/usr/bin/env bash
if [[ "\$*" == *"${version_file}"* ]]; then
  exit 1
fi
exec "${real_find}" "\$@"
EOF
chmod +x "${fail_find_bin}/find"
prepare_smoke_host
CCAS_VERSION_FILE="$version_file" FAKE_PS_LIST='4242 7200 uv run --directory /x/backend ccas-mcp' \
  host_run 0 "${fail_find_bin}:${FULL_PATH}" --driver=supervisord smoke all
assert_not_contains "$LAST_OUT" 'stale stdio MCP process'
assert_contains "$LAST_OUT" 'smoke check passed'
pass 'smoke still passes when ps is missing or find fails'

unset FAKE_REDIS_STATE_FILE
# launchd plist rendering escapes XML metacharacters in HOME paths.
XML_HOME="${TMP_ROOT}/home&dir<1>"
mkdir -p "$XML_HOME"
set +e
LAST_OUT="$(env \
  HOME="$XML_HOME" \
  XDG_STATE_HOME="$STATE_DIR" \
  PATH="${FAKE_BIN}:/usr/bin:/bin" \
  bash "$SCRIPT" --driver=launchd install worker 2>&1)"
LAST_RC=$?
set -e
[[ "$LAST_RC" == 0 ]] || fail "launchd install with XML chars in HOME failed: $LAST_OUT"
PLIST_OUT="${XML_HOME}/Library/LaunchAgents/com.ccas.worker.plist"
[[ -f "$PLIST_OUT" ]] || fail "launchd plist not rendered at $PLIST_OUT"
assert_contains "$(cat "$PLIST_OUT")" 'home&amp;dir&lt;1&gt;'
python3 -c 'import sys, xml.etree.ElementTree as ET; ET.parse(sys.argv[1])' "$PLIST_OUT" \
  || fail "rendered launchd plist is not valid XML: $(cat "$PLIST_OUT")"
pass 'launchd plist rendering XML-escapes special characters in paths'

[[ "$(real_env_state)" == "$REAL_ENV_BEFORE" ]] || fail 'the suite touched the real .env'
pass "the suite leaves the checkout's .env alone"
printf "\n${GREEN}All host-services tests passed.${NC}\n"
