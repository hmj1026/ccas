#!/usr/bin/env bash
# Install and operate non-Docker CCAS worker/scheduler/API services.
# Redis is host-managed and only health-checked, except 'recover --with-redis'.
# Recover supervisord services or run an independent watchdog.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_DIR="${ROOT_DIR}/backend"
RUNNER="${ROOT_DIR}/scripts/host-service-runner.sh"
SYSTEMD_TEMPLATE_DIR="${ROOT_DIR}/deploy/host-services/systemd"
LAUNCHD_TEMPLATE_DIR="${ROOT_DIR}/deploy/host-services/launchd"
SUPERVISORD_TEMPLATE_DIR="${ROOT_DIR}/deploy/host-services/supervisord"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
LAUNCHD_USER_DIR="${HOME}/Library/LaunchAgents"
SUPERVISORD_STATE_DIR="${XDG_STATE_HOME:-${HOME}/.local/state}/supervisord"
SUPERVISORD_CONF="${SUPERVISORD_STATE_DIR}/supervisord.conf"
SUPERVISORD_CONF_DIR="${SUPERVISORD_STATE_DIR}/conf.d"
SUPERVISORD_SOCKET="${SUPERVISORD_STATE_DIR}/supervisord.sock"
SUPERVISORD_PID="${SUPERVISORD_STATE_DIR}/supervisord.pid"
SUPERVISORD_LOG_DIR="${SUPERVISORD_STATE_DIR}/log"
SUPERVISORD_LOG="${SUPERVISORD_LOG_DIR}/supervisord.log"
USER_ID="$(id -u)"

usage() {
  cat <<'EOF'
Usage: ./scripts/host-services.sh [--driver=systemd|launchd|supervisord] <install|uninstall|status|restart|smoke> [worker|scheduler|api|mcp-http|all]
       ./scripts/host-services.sh [--driver=supervisord] recover [target] [--with-redis]
       ./scripts/host-services.sh bootstrap
       ./scripts/host-services.sh watchdog-check [--json] [watchdog options]
       ./scripts/host-services.sh watchdog-notify [watchdog options]
       ./scripts/host-services.sh watchdog-start [watchdog options]
       ./scripts/host-services.sh watchdog-stop
       ./scripts/host-services.sh watchdog-status

Commands:
  recover    supervisord driver only. Re-create what a restarted or replaced
             host lost, in order: preflight, dependencies, redis, supervisord,
             services, smoke. Stops at the first failing step and names it.
             Safe to repeat. Never runs sudo, a package manager, uv sync or
             alembic, and never creates or edits .env, the database or keys.
             With --with-redis, and only when Redis does not answer, it runs a
             loopback Redis as the supervisord program ccas-redis.
  watchdog-check   Probe Redis, worker, API, scheduler heartbeat, MCP HTTP and
             the time since the last successful ingestion. Exit 0 healthy,
             1 failing. Sends nothing; meant for external monitors.
  watchdog-notify  Probe once and send one Telegram message per state change.
  watchdog-start   Run watchdog-notify in a background loop outside supervisord.
  watchdog-stop    Stop that loop.
  watchdog-status  Exit 0 if that loop is running, 1 otherwise.
  install    Render and enable the selected services.
  uninstall  Stop, disable, and remove the selected service definitions.
  status     Show service-manager status for the selected services.
  restart    Restart the selected services.
  smoke      Check Redis (when needed), service state, RQ, heartbeat, API readiness,
             and MCP HTTP 401 without a Bearer token.
  bootstrap  Seed bank configs, categories and bank settings with uv run from
             backend/, in the Docker entrypoint's order: ccas.tools.bank_configs
             --apply, ccas.tools.categories --apply, ccas.tools.seed_bank_settings.
             Run it after 'alembic upgrade head' (this script never runs alembic).
             Takes no service argument, needs no service manager, is safe to
             repeat, and exits non-zero naming the first failing command.

The default target is all.
Redis is installed and upgraded by the host package manager. Only
'recover --with-redis' starts a private Redis; every other command only
health-checks it.

Without --driver, Linux prefers a usable systemd user bus and then falls back
to supervisord. macOS uses launchd. CCAS_HOST_SERVICE_DRIVER is the equivalent
environment override with lower priority than --driver.
EOF
}

RECOVER_STEP=""
RECOVER_REPORTED=0

die() {
  if [[ -n "$RECOVER_STEP" ]]; then
    RECOVER_REPORTED=1
    printf "ERROR: recover step '%s' failed: %s\n" "$RECOVER_STEP" "$1" >&2
  else
    printf 'ERROR: %s\n' "$1" >&2
  fi
  exit 1
}

recover_exit_trap() {
  local rc="$1"
  if [[ "$rc" -ne 0 && -n "$RECOVER_STEP" && "$RECOVER_REPORTED" == 0 ]]; then
    printf "ERROR: recover step '%s' failed: a command exited with status %s (see output above)\n" "$RECOVER_STEP" "$rc" >&2
  fi
}

recover_step() {
  RECOVER_STEP="$1"
  info "==> recover step: $1"
}

info() {
  printf '%s\n' "$1"
}

WITH_REDIS=0
DRIVER_SET=0
CLI_DRIVER=""
POSITIONAL=()
for arg in "$@"; do
  case "$arg" in
    --driver=*)
      [[ -z "$CLI_DRIVER" ]] || die "--driver may only be specified once"
      DRIVER_SET=1
      CLI_DRIVER="${arg#--driver=}"
      ;;
    --driver)
      usage >&2
      exit 2
      ;;
    --with-redis)
      WITH_REDIS=1
      ;;
    *)
      POSITIONAL+=("$arg")
      ;;
  esac
done

ACTION="${POSITIONAL[0]:-}"
TARGET="${POSITIONAL[1]:-all}"
case "$ACTION" in
  watchdog-check|watchdog-notify|watchdog-start|watchdog-stop|watchdog-status)
    if [[ "$DRIVER_SET" == 1 || "$WITH_REDIS" == 1 ]] ||
       [[ "$ACTION" =~ ^watchdog-(stop|status)$ && ${#POSITIONAL[@]} -gt 1 ]]; then
      usage >&2
      exit 2
    fi
    WATCHDOG_ARGS=("${POSITIONAL[@]:1}")
    TARGET=all
    ;;
  *)
    if [[ "$WITH_REDIS" == 1 && "$ACTION" != recover ]]; then
      echo 'ERROR: --with-redis is only valid with recover' >&2
      exit 2
    fi
    if [[ ${#POSITIONAL[@]} -gt 2 ]]; then
      usage >&2
      exit 2
    fi
    ;;
esac

case "$ACTION" in
  watchdog-check|watchdog-notify|watchdog-start|watchdog-stop|watchdog-status) ;;
  install|uninstall|status|restart|smoke|recover) ;;
  bootstrap)
    if [[ ${#POSITIONAL[@]} -ne 1 ]]; then
      usage >&2
      exit 2
    fi
    ;;
  -h|--help|help)
    usage
    exit 0
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac

if [[ "$ACTION" == recover ]]; then
  trap 'recover_exit_trap $?' EXIT
  recover_step preflight
fi

case "$TARGET" in
  worker|scheduler|api|mcp-http|all) ;;
  *)
    die "target must be worker, scheduler, api, mcp-http, or all"
    ;;
esac

HOST_PLATFORM="$(uname -s)"
case "$HOST_PLATFORM" in
  Linux)
    PLATFORM="linux"
    ;;
  Darwin)
    PLATFORM="macos"
    ;;
  *)
    PLATFORM="other"
    ;;
esac

UV_BIN="$(command -v uv || true)"

sed_replacement() {
  printf '%s' "$1" | sed 's/[\\&|]/\\&/g'
}

systemd_quote() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '"%s"' "$value"
}

supervisord_quote() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '"%s"' "$value"
}

xml_escape() {
  # sed, not ${value//x/...}: bash 5.2+ expands & in the replacement string.
  printf '%s' "$1" | sed \
    -e 's/&/\&amp;/g' \
    -e 's/</\&lt;/g' \
    -e 's/>/\&gt;/g' \
    -e 's/"/\&quot;/g' \
    -e "s/'/\\&apos;/g"
}

require_runtime() {
  if [[ -z "$UV_BIN" ]]; then
    die "uv is not on PATH; run uv sync --frozen from backend/ after installing uv"
  fi
  if [[ ! -x "$RUNNER" ]]; then
    die "service runner is not executable: $RUNNER"
  fi
}

systemd_available() {
  command -v systemctl >/dev/null 2>&1 || return 1
  systemctl --user show-environment >/dev/null 2>&1
}

supervisord_available() {
  [[ -n "$UV_BIN" ]] || return 1
  [[ -d "$BACKEND_DIR" ]] || return 1
  "$UV_BIN" run --directory "$BACKEND_DIR" --no-sync python -c \
    'import supervisor' >/dev/null 2>&1
}

systemd_capabilities() {
  printf '%s\n' worker scheduler
}

launchd_capabilities() {
  printf '%s\n' worker scheduler
}

supervisord_capabilities() {
  printf '%s\n' worker scheduler api mcp-http
}

select_driver() {
  local requested="${CLI_DRIVER:-${CCAS_HOST_SERVICE_DRIVER:-}}"

  if [[ -n "$requested" ]]; then
    case "$requested" in
      systemd|launchd|supervisord)
        DRIVER="$requested"
        return
        ;;
      *)
        die "driver must be systemd, launchd, or supervisord"
        ;;
    esac
  fi

  case "$PLATFORM" in
    macos)
      DRIVER="launchd"
      ;;
    linux)
      if systemd_available; then
        DRIVER="systemd"
      elif supervisord_available; then
        DRIVER="supervisord"
      else
        die "no usable host-service driver found; start a systemd user bus or run 'cd backend && uv sync --extra supervisor'"
      fi
      ;;
    other)
      if supervisord_available; then
        DRIVER="supervisord"
      else
        die "unsupported host platform: $HOST_PLATFORM; install supervisord or use Linux systemd/macOS launchd"
      fi
      ;;
  esac
}

assert_driver_contract() {
  local verb
  for verb in install uninstall status restart is_running capabilities; do
    declare -F "${DRIVER}_${verb}" >/dev/null \
      || die "internal error: driver '$DRIVER' missing ${verb}()"
  done
}

SELECTED_SERVICES=()
DRIVER_CAPABILITIES=()

resolve_selected_services() {
  local service found
  DRIVER_CAPABILITIES=()
  while IFS= read -r service; do
    [[ -n "$service" ]] && DRIVER_CAPABILITIES+=("$service")
  done < <("${DRIVER}_capabilities")

  if [[ "$TARGET" == "all" ]]; then
    SELECTED_SERVICES=("${DRIVER_CAPABILITIES[@]}")
    return
  fi

  found=0
  for service in "${DRIVER_CAPABILITIES[@]}"; do
    if [[ "$service" == "$TARGET" ]]; then
      found=1
      break
    fi
  done

  if [[ "$found" == 0 ]]; then
    if [[ "$TARGET" == "api" || "$TARGET" == "mcp-http" ]] && [[ "$DRIVER" != "supervisord" ]]; then
      die "$TARGET is only supported by supervisord; try --driver=supervisord"
    fi
    die "driver '$DRIVER' does not support target '$TARGET'"
  fi
  SELECTED_SERVICES=("$TARGET")
}

selected_services() {
  local service
  for service in "${SELECTED_SERVICES[@]}"; do
    printf '%s\n' "$service"
  done
}

api_selected() {
  local service
  for service in "${SELECTED_SERVICES[@]}"; do
    [[ "$service" == api ]] && return 0
  done
  return 1
}

mcp_http_selected() {
  local service
  for service in "${SELECTED_SERVICES[@]}"; do
    [[ "$service" == mcp-http ]] && return 0
  done
  return 1
}

needs_redis() {
  local service
  for service in "${SELECTED_SERVICES[@]}"; do
    case "$service" in
      worker|scheduler|api) return 0 ;;
    esac
  done
  return 1
}

service_unit_name() {
  printf 'ccas-%s.service' "$1"
}

service_label() {
  printf 'com.ccas.%s' "$1"
}

render_systemd_unit() {
  local service="$1"
  local template="${SYSTEMD_TEMPLATE_DIR}/ccas-${service}.service.in"
  local output
  output="${SYSTEMD_USER_DIR}/$(service_unit_name "$service")"
  local root backend runner uv
  root="$(sed_replacement "$(systemd_quote "$ROOT_DIR")")"
  backend="$(sed_replacement "$(systemd_quote "$BACKEND_DIR")")"
  runner="$(sed_replacement "$(systemd_quote "$RUNNER")")"
  uv="$(sed_replacement "$(systemd_quote "$UV_BIN")")"

  [[ -f "$template" ]] || die "missing systemd template: $template"
  mkdir -p "$SYSTEMD_USER_DIR"
  sed \
    -e "s|__CCAS_ROOT__|${root}|g" \
    -e "s|__CCAS_BACKEND__|${backend}|g" \
    -e "s|__CCAS_RUNNER__|${runner}|g" \
    -e "s|__UV_BIN__|${uv}|g" \
    "$template" > "$output"
  chmod 0644 "$output"
}

render_launchd_agent() {
  local service="$1"
  local template="${LAUNCHD_TEMPLATE_DIR}/com.ccas.${service}.plist.in"
  local output
  output="${LAUNCHD_USER_DIR}/$(service_label "$service").plist"
  local root backend runner uv home label
  root="$(sed_replacement "$(xml_escape "$ROOT_DIR")")"
  backend="$(sed_replacement "$(xml_escape "$BACKEND_DIR")")"
  runner="$(sed_replacement "$(xml_escape "$RUNNER")")"
  uv="$(sed_replacement "$(xml_escape "$UV_BIN")")"
  home="$(sed_replacement "$(xml_escape "$HOME")")"
  label="$(sed_replacement "$(xml_escape "$(service_label "$service")")")"

  [[ -f "$template" ]] || die "missing launchd template: $template"
  mkdir -p "$LAUNCHD_USER_DIR" "$HOME/Library/Logs"
  sed \
    -e "s|__CCAS_ROOT__|${root}|g" \
    -e "s|__CCAS_BACKEND__|${backend}|g" \
    -e "s|__CCAS_RUNNER__|${runner}|g" \
    -e "s|__UV_BIN__|${uv}|g" \
    -e "s|__HOME__|${home}|g" \
    -e "s|__LABEL__|${label}|g" \
    "$template" > "$output"
  chmod 0644 "$output"
}

render_supervisord_config() {
  local template="${SUPERVISORD_TEMPLATE_DIR}/supervisord.conf.in"
  local state confdir socket pid logdir logfile
  state="$(sed_replacement "$SUPERVISORD_STATE_DIR")"
  confdir="$(sed_replacement "$SUPERVISORD_CONF_DIR")"
  socket="$(sed_replacement "$SUPERVISORD_SOCKET")"
  pid="$(sed_replacement "$SUPERVISORD_PID")"
  logdir="$(sed_replacement "$SUPERVISORD_LOG_DIR")"
  logfile="$(sed_replacement "$SUPERVISORD_LOG")"

  [[ -f "$template" ]] || die "missing supervisord template: $template"
  mkdir -p "$SUPERVISORD_STATE_DIR" "$SUPERVISORD_CONF_DIR" "$SUPERVISORD_LOG_DIR"
  sed \
    -e "s|__CCAS_STATE_DIR__|${state}|g" \
    -e "s|__CCAS_CONF_DIR__|${confdir}|g" \
    -e "s|__CCAS_SOCKET__|${socket}|g" \
    -e "s|__CCAS_PIDFILE__|${pid}|g" \
    -e "s|__CCAS_LOGDIR__|${logdir}|g" \
    -e "s|__CCAS_LOGFILE__|${logfile}|g" \
    "$template" > "$SUPERVISORD_CONF"
  chmod 0600 "$SUPERVISORD_CONF"
}

render_supervisord_program() {
  local service="$1"
  local template="${SUPERVISORD_TEMPLATE_DIR}/ccas-${service}.conf.in"
  local output="${SUPERVISORD_CONF_DIR}/ccas-${service}.conf"
  local command runner backend uv logdir
  runner="$(sed_replacement "$(supervisord_quote "$RUNNER")")"
  uv="$(sed_replacement "$(supervisord_quote "$UV_BIN")")"
  backend="$(sed_replacement "$BACKEND_DIR")"
  logdir="$(sed_replacement "$SUPERVISORD_LOG_DIR")"

  [[ -f "$template" ]] || die "missing supervisord program template: $template"
  case "$service" in
    worker|scheduler|api|mcp-http) ;;
    *) die "unsupported supervisord service: $service" ;;
  esac
  command="${runner} ${service} ${uv}"
  sed \
    -e "s|__CCAS_COMMAND__|${command}|g" \
    -e "s|__CCAS_BACKEND__|${backend}|g" \
    -e "s|__CCAS_LOGDIR__|${logdir}|g" \
    "$template" > "$output"
  chmod 0600 "$output"
}

supervisord_ctl() {
  "$UV_BIN" run --directory "$BACKEND_DIR" --no-sync supervisorctl \
    -c "$SUPERVISORD_CONF" "$@"
}

supervisord_daemon_is_running() {
  local pid
  pid="$(supervisord_ctl pid 2>/dev/null)" || return 1
  [[ "$pid" =~ ^[[:space:]]*[0-9]+[[:space:]]*$ ]]
}

supervisord_ensure_daemon() {
  render_supervisord_config
  if supervisord_daemon_is_running; then
    return
  fi

  "$UV_BIN" run --directory "$BACKEND_DIR" --no-sync supervisord \
    -c "$SUPERVISORD_CONF" >/dev/null 2>&1 \
    || die "failed to start supervisord; inspect $SUPERVISORD_LOG"

  for _ in 1 2 3 4 5 6 7 8 9 10; do
    supervisord_daemon_is_running && return
    sleep 1
  done
  die "supervisord did not become ready; inspect $SUPERVISORD_LOG"
}

supervisord_require_daemon() {
  supervisord_daemon_is_running \
    || die "supervisord is not running; run install first"
}

redis_url() {
  (
    cd "$BACKEND_DIR"
    "$UV_BIN" run --no-sync python -c \
      'from ccas.config import get_settings; print(get_settings().redis_url)'
  )
}

heartbeat_path() {
  (
    cd "$BACKEND_DIR"
    "$UV_BIN" run --no-sync python -c \
      'from pathlib import Path; from ccas.config import get_settings; p=get_settings().scheduler_heartbeat_path; print(p if p.is_absolute() else Path.cwd() / p)'
  )
}

api_port() {
  (
    cd "$BACKEND_DIR"
    "$UV_BIN" run --no-sync python -c \
      'from ccas.config import get_settings; print(get_settings().api_port)'
  )
}

mcp_http_port() {
  (
    cd "$BACKEND_DIR"
    "$UV_BIN" run --no-sync python -c \
      'from ccas.config import get_settings; print(get_settings().mcp_http_port)'
  )
}

check_redis() {
  command -v redis-cli >/dev/null 2>&1 || die "redis-cli is required; install host Redis first"
  local url="$1"
  local reply
  reply="$(redis-cli -u "$url" ping 2>/dev/null || true)"
  [[ "$reply" == "PONG" ]] || die "Redis did not answer PONG; start the host Redis service"
}

preflight() {
  [[ -d "$BACKEND_DIR" ]] || die "backend directory not found: $BACKEND_DIR"
  [[ -f "$ROOT_DIR/.env" ]] || die "create $ROOT_DIR/.env before installing host services"
  if needs_redis; then
    local url
    url="$(redis_url)" || die "cannot load CCAS settings; check API_TOKEN and .env"
    check_redis "$url"
  fi
}

systemd_install() {
  local service="$1"
  render_systemd_unit "$service"
  systemctl --user daemon-reload
  systemctl --user enable --now "$(service_unit_name "$service")"
}

launchd_install() {
  local service="$1"
  local label plist
  label="$(service_label "$service")"
  plist="${LAUNCHD_USER_DIR}/${label}.plist"
  render_launchd_agent "$service"
  launchctl bootout "gui/${USER_ID}" "$plist" 2>/dev/null || true
  launchctl bootstrap "gui/${USER_ID}" "$plist"
  launchctl enable "gui/${USER_ID}/${label}"
  launchctl kickstart -k "gui/${USER_ID}/${label}"
}

systemd_uninstall() {
  local service="$1"
  local unit
  unit="$(service_unit_name "$service")"
  systemctl --user disable --now "$unit" 2>/dev/null || true
  rm -f "${SYSTEMD_USER_DIR}/${unit}"
  systemctl --user daemon-reload
}

systemd_status() {
  systemctl --user --no-pager --full status "$(service_unit_name "$1")"
}

systemd_restart() {
  systemctl --user restart "$(service_unit_name "$1")"
}

systemd_is_running() {
  systemctl --user is-active --quiet "$(service_unit_name "$1")"
}

launchd_uninstall() {
  local service="$1"
  local label plist
  label="$(service_label "$service")"
  plist="${LAUNCHD_USER_DIR}/${label}.plist"
  launchctl bootout "gui/${USER_ID}" "$plist" 2>/dev/null || true
  rm -f "$plist"
}

launchd_status() {
  launchctl print "gui/${USER_ID}/$(service_label "$1")"
}

launchd_restart() {
  launchctl kickstart -k "gui/${USER_ID}/$(service_label "$1")"
}

launchd_is_running() {
  launchctl print "gui/${USER_ID}/$(service_label "$1")" >/dev/null
}

supervisord_install() {
  local service="$1"
  supervisord_ensure_daemon
  render_supervisord_program "$service"
  supervisord_ctl reread
  supervisord_ctl update
  supervisord_ctl start "ccas-${service}"
}

supervisord_uninstall() {
  local service="$1"
  local config="${SUPERVISORD_CONF_DIR}/ccas-${service}.conf"
  supervisord_require_daemon
  if [[ -f "$config" ]]; then
    supervisord_ctl stop "ccas-${service}" >/dev/null 2>&1 || true
    rm -f "$config"
    supervisord_ctl reread
    supervisord_ctl update
  fi
}

supervisord_status() {
  local service="$1"
  supervisord_require_daemon
  supervisord_ctl status "ccas-${service}"
}

supervisord_restart() {
  local service="$1"
  supervisord_require_daemon
  supervisord_ctl restart "ccas-${service}"
}

supervisord_is_running() {
  local service="$1"
  local output state
  output="$(supervisord_ctl status "ccas-${service}" 2>/dev/null)" || return 1
  state="$(printf '%s\n' "$output" | awk 'NR == 1 { print $2; exit }')"
  [[ "$state" == RUNNING ]]
}

install_one() {
  "${DRIVER}_install" "$1"
  info "installed and started $1"
}

uninstall_one() {
  "${DRIVER}_uninstall" "$1"
  info "uninstalled $1"
}

status_one() {
  "${DRIVER}_status" "$1"
}

restart_one() {
  "${DRIVER}_restart" "$1"
  info "restarted $1"
}

service_is_running() {
  "${DRIVER}_is_running" "$1"
}

report_stale_stdio_mcp() {
  local version_file="${CCAS_VERSION_FILE:-${BACKEND_DIR}/src/ccas/__init__.py}"
  local listing pid etimes args minutes found
  [[ -f "$version_file" ]] || return 0
  if ! command -v ps >/dev/null 2>&1; then
    info "stdio MCP process check skipped: ps is not available"
    return 0
  fi
  # -ww prevents Linux ps from truncating long args at 80 columns without a tty.
  if ! listing="$(ps -ww -eo pid=,etimes=,args= 2>/dev/null)"; then
    info "stdio MCP process check skipped: this ps does not support 'etimes'"
    return 0
  fi
  while read -r pid etimes args; do
    [[ "$pid" =~ ^[0-9]+$ && "$etimes" =~ ^[0-9]+$ ]] || continue
    [[ "$args" == *ccas-mcp* || "$args" == *ccas.mcp* ]] || continue
    if [[ "$args" == *ccas-mcp-http* || "$args" == *ccas.mcp.http* ]]; then continue; fi
    minutes=$(((10#$etimes + 59) / 60))
    ((minutes > 0)) || continue
    found="$(find "$version_file" -mmin "-${minutes}" -print -quit 2>/dev/null || true)"
    if [[ -n "$found" ]]; then
      info "stale stdio MCP process: pid=${pid} started before the last upgrade; reconnect its MCP client (this script does not stop it)"
    fi
  done <<<"$listing"
  return 0
}

smoke() {
  local url=""
  local heartbeat=""
  local service
  local code
  local port
  local api_url
  local mcp_url
  if needs_redis; then
    url="$(redis_url)" || die "cannot load CCAS settings; check API_TOKEN and .env"
    check_redis "$url"
  fi
  for service in "${SELECTED_SERVICES[@]}"; do
    service_is_running "$service" || die "$service is not running"
  done
  if needs_redis; then
    "$UV_BIN" run --directory "$BACKEND_DIR" --no-sync rq info \
      --url "$url" --raw -Q >/dev/null \
      || die "RQ queue check failed"
  fi
  if [[ "$TARGET" == all || "$TARGET" == scheduler ]]; then
    heartbeat="$(heartbeat_path)" || die "cannot load scheduler heartbeat path; check API_TOKEN and .env"
    [[ -f "$heartbeat" ]] || die "scheduler heartbeat is missing: $heartbeat"
    [[ -n "$(find "$heartbeat" -mmin -2 -print -quit)" ]] \
      || die "scheduler heartbeat is older than two minutes: $heartbeat"
  fi
  if api_selected; then
    command -v curl >/dev/null 2>&1 || die "curl is required for the api readiness check"
    port="$(api_port)" || die "cannot load API port; check API_TOKEN and .env"
    api_url="http://127.0.0.1:${port}/health/ready"
    code="$(curl -s -o /dev/null -w '%{http_code}' \
      "$api_url" 2>/dev/null || printf '000')"
    [[ "$code" == 200 ]] \
      || die "API readiness check failed (http_code=$code) at $api_url"
  fi
  if mcp_http_selected; then
    command -v curl >/dev/null 2>&1 || die "curl is required for the MCP HTTP auth check"
    port="$(mcp_http_port)" || die "cannot load MCP HTTP port; check API_TOKEN and .env"
    mcp_url="http://127.0.0.1:${port}/mcp"
    code="$(curl -s -o /dev/null -w '%{http_code}' \
      -H 'Accept: application/json, text/event-stream' \
      "$mcp_url" 2>/dev/null || printf '000')"
    [[ "$code" == 401 ]] \
      || die "MCP HTTP auth check failed (http_code=$code) at $mcp_url"
  fi
  report_stale_stdio_mcp
  info "smoke check passed"
}

# Seed the tables an empty database needs, in the order scripts/docker-entrypoint.sh
# db_bootstrap() runs them. Every tool is idempotent, so repeating is safe.
# Unlike the entrypoint, a non-zero exit from seed_bank_settings stops the step:
# an operator who runs it explicitly wants to know that the seed did not happen.
# That tool returns 0 with only a warning when banks.yaml is missing or
# unparsable; bank_configs reads the same file and fails first.
bootstrap() {
  local -a steps=(
    "ccas.tools.bank_configs --apply"
    "ccas.tools.categories --apply"
    "ccas.tools.seed_bank_settings"
  )
  local step
  [[ -n "$UV_BIN" ]] \
    || die "uv is not on PATH; run uv sync --frozen from backend/ after installing uv"
  [[ -d "$BACKEND_DIR" ]] || die "backend directory not found: $BACKEND_DIR"
  for step in "${steps[@]}"; do
    info "==> uv run python -m ${step}"
    # shellcheck disable=SC2086 # step is a fixed, space-separated argument list
    (cd "$BACKEND_DIR" && "$UV_BIN" run python -m $step) \
      || die "bootstrap failed: 'uv run python -m ${step}' exited non-zero (see output above); run it from backend/ to retry"
  done
  info "bootstrap complete"
}

pkg_install_hint() {
  if command -v apt-get >/dev/null; then
    case "$1" in
      redis) echo 'sudo apt-get install -y redis-server redis-tools' ;;
      tesseract) echo 'sudo apt-get install -y tesseract-ocr tesseract-ocr-chi-tra' ;;
    esac
  elif command -v brew >/dev/null; then
    case "$1" in
      redis) echo 'brew install redis' ;;
      tesseract) echo 'brew install tesseract tesseract-lang' ;;
    esac
  elif [[ "$1" == redis ]]; then
    echo 'install redis-server and redis-cli with your package manager'
  else
    echo 'install tesseract and its chi_tra language data with your package manager'
  fi
}

diagnose_dependencies() {
  local name path
  for name in redis-cli redis-server tesseract; do
    if path="$(command -v "$name")"; then
      info "dependency $name: ok ($path)"
    elif [[ "$name" == tesseract ]]; then
      info "dependency tesseract: MISSING (optional; merchant OCR is skipped without it) - install: $(pkg_install_hint tesseract)"
    else
      info "dependency $name: MISSING - install: $(pkg_install_hint redis)"
    fi
  done
  if needs_redis && ! command -v redis-cli >/dev/null; then
    die "redis-cli is missing; install it with: $(pkg_install_hint redis) (this script never runs sudo or a package manager)"
  fi
}

redis_answers() {
  [[ "$(redis-cli -u "$1" ping 2>/dev/null || true)" == PONG ]]
}

render_supervisord_redis() {
  local dir="${XDG_STATE_HOME:-${HOME}/.local/state}/ccas/redis"
  local output="$SUPERVISORD_CONF_DIR/ccas-redis.conf" command
  mkdir -p "$dir"
  command="$(supervisord_quote "$2") --bind 127.0.0.1 --port $1 --protected-mode yes --daemonize no --dir $(supervisord_quote "$dir") --dbfilename dump.rdb"
  sed -e "s|__CCAS_REDIS_COMMAND__|$(sed_replacement "$command")|g" \
    -e "s|__CCAS_REDIS_DIR__|$(sed_replacement "$dir")|g" \
    -e "s|__CCAS_LOGDIR__|$(sed_replacement "$SUPERVISORD_LOG_DIR")|g" \
    "$SUPERVISORD_TEMPLATE_DIR/ccas-redis.conf.in" > "$output"
  chmod 0600 "$output"
}

start_private_redis() {
  local pattern='^redis://(localhost|127\.0\.0\.1)(:([0-9]+))?(/[0-9]+)?$'
  local port redis_server_bin deadline timeout="${CCAS_RECOVER_REDIS_TIMEOUT:-10}"
  [[ "$1" =~ $pattern ]] || die "--with-redis only manages a password-less loopback Redis (redis://localhost:<port>/<db> or redis://127.0.0.1:<port>/<db>); REDIS_URL has another form, so start that Redis yourself"
  port="${BASH_REMATCH[3]:-6379}"
  [[ "$timeout" =~ ^[0-9]+$ ]] || die "CCAS_RECOVER_REDIS_TIMEOUT must be a whole number of seconds"
  redis_server_bin="$(command -v redis-server || true)"
  [[ -n "$redis_server_bin" ]] || die "redis-server is missing; install it with: $(pkg_install_hint redis) (this script never runs sudo or a package manager)"
  supervisord_ensure_daemon
  render_supervisord_redis "$port" "$redis_server_bin"
  supervisord_ctl reread
  supervisord_ctl update
  # update may already have started Redis. PONG determines readiness.
  supervisord_ctl start ccas-redis || true
  deadline=$((SECONDS + 10#$timeout))
  until redis_answers "$1"; do
    ((SECONDS < deadline)) || die "private Redis did not answer PONG within ${timeout}s; inspect ${SUPERVISORD_LOG_DIR}/ccas-redis.error.log"
    sleep 1
  done
  info "private Redis started under supervisord (ccas-redis, 127.0.0.1:${port})"
}

recover() {
  local url service timeout deadline
  [[ "$DRIVER" == supervisord ]] || die "recover is only supported by the supervisord driver; rerun with --driver=supervisord"
  [[ -d "$BACKEND_DIR" ]] || die "backend directory not found: $BACKEND_DIR"
  [[ -f "$ROOT_DIR/.env" ]] || die "create $ROOT_DIR/.env before recovering host services; recover never creates or edits it"
  supervisord_available || die "supervisord is not available in the backend environment; run: cd backend && uv sync --frozen --extra supervisor"

  recover_step dependencies
  diagnose_dependencies

  recover_step redis
  if ! needs_redis; then
    info "selected services do not need Redis; skipping"
  else
    url="$(redis_url)" || die "cannot load CCAS settings; check API_TOKEN and .env"
    if redis_answers "$url"; then
      info "Redis already answers PONG; leaving it as is"
    elif [[ "$WITH_REDIS" != 1 ]]; then
      die "Redis did not answer PONG and private Redis is not enabled; start the host Redis service, or rerun with --with-redis to run a loopback Redis under supervisord"
    else
      start_private_redis "$url"
    fi
  fi

  recover_step supervisord
  supervisord_ensure_daemon
  info "supervisord is running"

  recover_step services
  for service in "${SELECTED_SERVICES[@]}"; do install_one "$service"; done

  recover_step smoke
  timeout="${CCAS_RECOVER_SMOKE_TIMEOUT:-60}"
  [[ "$timeout" =~ ^[0-9]+$ ]] || die "CCAS_RECOVER_SMOKE_TIMEOUT must be a whole number of seconds"
  deadline=$((SECONDS + 10#$timeout))
  while ((SECONDS < deadline)); do
    # Every failing check inside smoke() calls die (exit 1), so explicit error returns suffice.
    if (smoke) >/dev/null 2>&1; then break; fi
    sleep 2
  done
  smoke
  RECOVER_STEP=""
  info "recover complete"
}

WATCHDOG_STATE_DIR="${XDG_STATE_HOME:-${HOME}/.local/state}/ccas/watchdog"
WATCHDOG_PIDFILE="${WATCHDOG_STATE_DIR}/watchdog.pid"
WATCHDOG_LOG="${WATCHDOG_STATE_DIR}/watchdog.log"
WATCHDOG_PYTHON="${BACKEND_DIR}/.venv/bin/python"
WATCHDOG_PROC_DIR="${CCAS_WATCHDOG_PROC_DIR:-/proc}"

watchdog_python() {
  "$UV_BIN" run --directory "$BACKEND_DIR" --no-sync python -m ccas.tools.host_watchdog "$@"
}

# Print the live watchdog PID and return 0 when running, 1 when not running,
# or 2 when neither ps nor /proc/<pid>/cmdline is available to verify the PID.
watchdog_pid() {
  local pid args cmdline_file
  [[ -f "$WATCHDOG_PIDFILE" ]] || return 1
  pid="$(cat "$WATCHDOG_PIDFILE")"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  cmdline_file="${WATCHDOG_PROC_DIR}/${pid}/cmdline"
  if command -v ps >/dev/null 2>&1; then
    # -ww prevents Linux ps from truncating long args at 80 columns without a tty.
    args="$(ps -ww -p "$pid" -o args= 2>/dev/null)" || return 1
  elif [[ -r "$cmdline_file" ]]; then
    args="$(tr '\0' ' ' <"$cmdline_file" 2>/dev/null)" || return 2
  else
    return 2
  fi
  grep -Fq 'ccas.tools.host_watchdog' <<<"$args" || return 1
  printf '%s\n' "$pid"
}

watchdog_die_no_procps() {
  die "cannot inspect watchdog process: neither ps nor ${WATCHDOG_PROC_DIR}/<pid>/cmdline is available (install procps)"
}

pidfile_inode() {
  [[ -f "$1" ]] || return 1
  ls -1i "$1" 2>/dev/null | awk 'NR == 1 { print $1 }'
}

run_watchdog() {
  local pid existing deadline file_pid pre_inode cur_inode rc
  [[ -d "$BACKEND_DIR" ]] || die "backend directory not found: $BACKEND_DIR"
  case "$ACTION" in
    watchdog-check)
      [[ -n "$UV_BIN" ]] \
        || die "uv is not on PATH; run uv sync --frozen from backend/ after installing uv"
      watchdog_python check ${WATCHDOG_ARGS[@]+"${WATCHDOG_ARGS[@]}"} || exit $?
      exit 0
      ;;
    watchdog-notify)
      [[ -n "$UV_BIN" ]] \
        || die "uv is not on PATH; run uv sync --frozen from backend/ after installing uv"
      watchdog_python notify ${WATCHDOG_ARGS[@]+"${WATCHDOG_ARGS[@]}"} || exit $?
      exit 0
      ;;
    watchdog-start)
      rc=0
      pid="$(watchdog_pid)" || rc=$?
      if [[ "$rc" -eq 2 ]]; then
        watchdog_die_no_procps
      elif [[ "$rc" -eq 0 ]]; then
        info "watchdog already running (pid ${pid})"
        exit 0
      fi
      [[ -x "$WATCHDOG_PYTHON" ]] \
        || die "backend virtualenv python not found: ${WATCHDOG_PYTHON}; run: cd backend && uv sync --frozen"
      mkdir -p "$WATCHDOG_STATE_DIR"
      # Record the pre-launch inode without removing the pidfile (a concurrent
      # winner may own it). atomic_write_bytes replaces via temp+rename, so a
      # freshly written pidfile always has a different inode even inside 1s mtime.
      pre_inode="$(pidfile_inode "$WATCHDOG_PIDFILE" || true)"
      # Run Python directly (not via uv) so $! is the loop process itself and
      # cannot leave an orphan child behind. Python writes --pid-file after flock.
      (
        cd "$BACKEND_DIR" && exec nohup "$WATCHDOG_PYTHON" -m ccas.tools.host_watchdog loop \
          ${WATCHDOG_ARGS[@]+"${WATCHDOG_ARGS[@]}"} \
          --pid-file "$WATCHDOG_PIDFILE"
      ) </dev/null >>"$WATCHDOG_LOG" 2>&1 &
      pid=$!
      deadline=$((SECONDS + 15))
      while true; do
        if [[ -f "$WATCHDOG_PIDFILE" ]]; then
          file_pid="$(cat "$WATCHDOG_PIDFILE" 2>/dev/null || true)"
          cur_inode="$(pidfile_inode "$WATCHDOG_PIDFILE" || true)"
          if [[ "$file_pid" == "$pid" && -n "$cur_inode" && "$cur_inode" != "$pre_inode" ]]; then
            info "watchdog started (pid ${pid}); log: ${WATCHDOG_LOG}"
            exit 0
          fi
        fi
        if ! kill -0 "$pid" 2>/dev/null; then
          wait "$pid" 2>/dev/null || true
          # If a concurrent start won the flock race, wait briefly for its pidfile.
          if [[ -f "$WATCHDOG_LOG" ]] && grep -Fq 'loop is already running' "$WATCHDOG_LOG"; then
            for _ in 1 2 3 4 5 6 7 8 9 10; do
              rc=0
              existing="$(watchdog_pid)" || rc=$?
              if [[ "$rc" -eq 2 ]]; then
                watchdog_die_no_procps
              elif [[ "$rc" -eq 0 ]]; then
                info "watchdog already running (pid ${existing})"
                exit 0
              fi
              sleep 0.1
            done
          fi
          rc=0
          existing="$(watchdog_pid)" || rc=$?
          if [[ "$rc" -eq 2 ]]; then
            watchdog_die_no_procps
          elif [[ "$rc" -eq 0 ]]; then
            info "watchdog already running (pid ${existing})"
            exit 0
          fi
          printf 'ERROR: watchdog failed to start (pid %s exited early)\n' "$pid" >&2
          if [[ -f "$WATCHDOG_LOG" ]]; then
            tail -n 20 "$WATCHDOG_LOG" >&2
          fi
          exit 1
        fi
        if ((SECONDS >= deadline)); then
          kill "$pid" 2>/dev/null || true
          wait "$pid" 2>/dev/null || true
          printf 'ERROR: watchdog did not write pidfile within 15s (killed pid %s)\n' "$pid" >&2
          if [[ -f "$WATCHDOG_LOG" ]]; then
            tail -n 20 "$WATCHDOG_LOG" >&2
          fi
          exit 1
        fi
        sleep 0.1
      done
      ;;
    watchdog-stop)
      rc=0
      pid="$(watchdog_pid)" || rc=$?
      if [[ "$rc" -eq 2 ]]; then
        watchdog_die_no_procps
      elif [[ "$rc" -eq 0 ]]; then
        kill "$pid"
        rm -f "$WATCHDOG_PIDFILE"
        info "watchdog stopped"
      else
        rm -f "$WATCHDOG_PIDFILE"
        info "watchdog is not running"
      fi
      exit 0
      ;;
    watchdog-status)
      rc=0
      pid="$(watchdog_pid)" || rc=$?
      if [[ "$rc" -eq 2 ]]; then
        watchdog_die_no_procps
      elif [[ "$rc" -eq 0 ]]; then
        info "watchdog running (pid ${pid})"
        exit 0
      else
        info "watchdog is not running"
        exit 1
      fi
      ;;
  esac
}

if [[ "$ACTION" == bootstrap ]]; then
  bootstrap
  exit 0
fi

case "$ACTION" in
  watchdog-check|watchdog-notify|watchdog-start|watchdog-stop|watchdog-status)
    run_watchdog
    ;;
esac

select_driver
assert_driver_contract
resolve_selected_services

if [[ "${CCAS_HOST_SERVICES_DRY_RUN:-0}" == 1 ]]; then
  info "driver=${DRIVER}"
  info "targets=${SELECTED_SERVICES[*]}"
  exit 0
fi

require_runtime

case "$ACTION" in
  recover) recover ;;
  install)
    preflight
    for service in "${SELECTED_SERVICES[@]}"; do install_one "$service"; done
    ;;
  uninstall)
    for service in "${SELECTED_SERVICES[@]}"; do uninstall_one "$service"; done
    ;;
  status)
    for service in "${SELECTED_SERVICES[@]}"; do status_one "$service"; done
    ;;
  restart)
    for service in "${SELECTED_SERVICES[@]}"; do restart_one "$service"; done
    ;;
  smoke)
    preflight
    smoke
    ;;
esac
