#!/usr/bin/env bash
# Host workstation controller for sharing a locally attached USB OpenHarmony
# HDC board to a remote Linux build server with ZERO inbound ports.
#
# Starts a loopback-only staging relay daemon (127.0.0.1:<RELAY_PORT>), opens a
# multiplexed SSH reverse tunnel to the build server forwarding both:
#   - 127.0.0.1:<RELAY_HDC_PORT> -> local 127.0.0.1:<RELAY_LOCAL_HDC_PORT> (raw HDC)
#   - 127.0.0.1:<RELAY_PORT>     -> local 127.0.0.1:<RELAY_PORT>           (staging relay)
# and registers this host in the shared server directory (/var/tmp/hdc-relay).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
RELAY_SERVER_PY="${REPO_ROOT}/server/hdc-relay-server.py"
RELAY_CLIENT_PY="${REPO_ROOT}/client/board-relay.py"
HDC_WRAPPER_SH="${REPO_ROOT}/client/hdc-wrapper.sh"
SERVER_USAGE_MD="${REPO_ROOT}/docs/SERVER_USAGE.md"
HOST_ENV_EXAMPLE="${REPO_ROOT}/examples/host.env.example"

CONFIG_FILE="${HDC_RELAY_CONFIG:-$HOME/.config/hdc-relay/host.env}"

usage() {
  cat <<'EOF'
Usage: hdc-relay-host.sh [--config <host.env>] <subcommand> [args...]

Subcommands:
  init [--force]
      Create a starter config at ~/.config/hdc-relay/host.env and print the
      matching ~/.ssh/config snippet.

  start
      Start the local loopback staging relay daemon, establish the SSH reverse
      tunnel to the build server, sync shared client tools & host registration,
      and verify end-to-end connectivity.

  status
      Show local daemon status, SSH tunnel status, remote forwarded ports,
      registered hosts table, and relay health.

  stop
      Close the SSH reverse tunnel (immediately closing remote ports) and stop
      the local relay daemon.

  sync
      Re-sync board-relay, hdc wrapper, per-port token, host registration, and
      server README to the remote build server.

  set-desc "<device description>"
      Update this host's sharer-maintained device description (saved in
      <RELAY_STATE_DIR>/device.desc, reflected live in status/targets, and
      synced immediately to the build server if the tunnel is active).

  hosts
      Display all registered hosts on the build server and their ONLINE status.

  clean [--all | --job-id <id>]
      Clean expired or idle staged directories in the local staging directory.

  log [lines]
      Tail the local relay daemon log (default 80 lines).
EOF
}

die() {
  echo "ERROR: $*" >&2
  exit 1
}

# Parse optional global --config flag before subcommand
while [ $# -gt 0 ]; do
  case "$1" in
    --config|-c)
      [ $# -ge 2 ] || die "--config requires a file path"
      CONFIG_FILE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      break
      ;;
  esac
done

SUBCMD="${1:-help}"
shift || true

load_config() {
  if [ -r "$CONFIG_FILE" ]; then
    # shellcheck disable=SC1090
    . "$CONFIG_FILE"
  fi
  RELAY_SSH_HOST="${RELAY_SSH_HOST:-}"
  RELAY_HOST_ALIAS="${RELAY_HOST_ALIAS:-$(hostname -s 2>/dev/null || echo host1)}"
  RELAY_HOST_OWNER="${RELAY_HOST_OWNER:-$(whoami)}"
  RELAY_HOST_NOTES="${RELAY_HOST_NOTES:-USB HDC workstation}"
  RELAY_DEVICE_DESC="${RELAY_DEVICE_DESC:-$RELAY_HOST_NOTES}"
  RELAY_LOCAL_HDC_PORT="${RELAY_LOCAL_HDC_PORT:-8710}"
  RELAY_HDC_PORT="${RELAY_HDC_PORT:-18710}"
  RELAY_PORT="${RELAY_PORT:-18722}"
  RELAY_STAGE_DIR="${RELAY_STAGE_DIR:-/tmp/hdc-stage}"
  RELAY_STATE_DIR="${RELAY_STATE_DIR:-$HOME/.config/hdc-relay}"
  RELAY_RETAIN_SECONDS="${RELAY_RETAIN_SECONDS:-600}"
  RELAY_MIN_FREE_BYTES="${RELAY_MIN_FREE_BYTES:-5368709120}"
  RELAY_REMOTE_DIR="${RELAY_REMOTE_DIR:-/var/tmp/hdc-relay}"
  RELAY_REMOTE_HDC_SRC="${RELAY_REMOTE_HDC_SRC:-}"
  RELAY_CONTROL_PATH="${RELAY_CONTROL_PATH:-${RELAY_STATE_DIR}/ssh-cm-%C}"
}

require_ssh_host() {
  [ -n "${RELAY_SSH_HOST:-}" ] || die "RELAY_SSH_HOST is not set. Run 'hdc-relay-host.sh init' and edit ${CONFIG_FILE}."
  [ "$RELAY_HDC_PORT" != "8710" ] || die "RELAY_HDC_PORT must not be 8710 (reserved on server)."
  [ "$RELAY_PORT" != "8710" ] || die "RELAY_PORT must not be 8710 (reserved on server)."
  [ "$RELAY_HDC_PORT" != "$RELAY_PORT" ] || die "RELAY_HDC_PORT and RELAY_PORT must be distinct."
}

ssh_ctl() {
  ssh -o BatchMode=yes \
      -o ControlPath="$RELAY_CONTROL_PATH" \
      "$@"
}

relay_is_running() {
  local pid_file="${RELAY_STATE_DIR}/relay.pid"
  [ -r "$pid_file" ] || return 1
  local pid
  pid="$(cat "$pid_file" 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  [ -r "/proc/${pid}/cmdline" ] || return 1
  tr '\0' ' ' < "/proc/${pid}/cmdline" | grep -q "hdc-relay-server.py"
}

read_device_desc() {
  local desc_file="${RELAY_STATE_DIR}/device.desc"
  if [ -r "$desc_file" ]; then
    local val
    val="$(grep -v '^[[:space:]]*#' "$desc_file" | sed '/^[[:space:]]*$/d' | paste -sd ' | ' -)"
    if [ -n "$val" ]; then
      printf '%s' "$val"
      return 0
    fi
  fi
  printf '%s' "${RELAY_DEVICE_DESC:-$RELAY_HOST_NOTES}"
}

ensure_relay_daemon() {
  mkdir -p "$RELAY_STAGE_DIR" "$RELAY_STATE_DIR"
  chmod 700 "$RELAY_STATE_DIR"
  local device_desc
  device_desc="$(read_device_desc)"
  if ! relay_is_running; then
    [ -f "$RELAY_SERVER_PY" ] || die "Relay server script not found: $RELAY_SERVER_PY"
    python3 "$RELAY_SERVER_PY" \
      --daemon \
      --host 127.0.0.1 \
      --port "$RELAY_PORT" \
      --stage-dir "$RELAY_STAGE_DIR" \
      --state-dir "$RELAY_STATE_DIR" \
      --hdc-server "127.0.0.1:${RELAY_LOCAL_HDC_PORT}" \
      --retain-seconds "$RELAY_RETAIN_SECONDS" \
      --min-free-bytes "$RELAY_MIN_FREE_BYTES" \
      --device-desc "$device_desc" \
      --log-file "${RELAY_STATE_DIR}/relay.log"
    local i
    for i in $(seq 1 30); do
      if relay_is_running && [ -r "${RELAY_STATE_DIR}/token" ] && \
         python3 -c "import socket; s=socket.create_connection(('127.0.0.1', ${RELAY_PORT}), 0.5); s.close()" >/dev/null 2>&1; then
        return 0
      fi
      sleep 0.1
    done
    die "hdc-relay-server.py failed to start; inspect ${RELAY_STATE_DIR}/relay.log"
  fi
}

stop_relay_daemon() {
  local pid_file="${RELAY_STATE_DIR}/relay.pid"
  if relay_is_running; then
    local pid
    pid="$(cat "$pid_file")"
    kill -TERM "$pid" 2>/dev/null || true
    local i
    for i in $(seq 1 30); do
      relay_is_running || break
      sleep 0.1
    done
    if relay_is_running; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
    echo "Stopped local hdc-relay daemon (pid=${pid})."
  fi
}

ensure_tunnel() {
  ensure_relay_daemon
  if ! ssh_ctl -O check "$RELAY_SSH_HOST" >/dev/null 2>&1; then
    ssh -fMN \
      -o BatchMode=yes \
      -o ExitOnForwardFailure=yes \
      -o ServerAliveInterval=30 \
      -o ServerAliveCountMax=3 \
      -o ControlMaster=yes \
      -o ControlPath="$RELAY_CONTROL_PATH" \
      -o ControlPersist=yes \
      -R "127.0.0.1:${RELAY_HDC_PORT}:127.0.0.1:${RELAY_LOCAL_HDC_PORT}" \
      -R "127.0.0.1:${RELAY_PORT}:127.0.0.1:${RELAY_PORT}" \
      "$RELAY_SSH_HOST"
  fi
}

sync_remote() {
  local token_file="${RELAY_STATE_DIR}/token"
  [ -r "$token_file" ] || die "Missing local relay token: $token_file"

  ssh_ctl "$RELAY_SSH_HOST" "
    umask 022
    mkdir -p '${RELAY_REMOTE_DIR}' '${RELAY_REMOTE_DIR}/tokens' '${RELAY_REMOTE_DIR}/hosts.d'
    chmod 755 '${RELAY_REMOTE_DIR}' 2>/dev/null || true
    chmod 1777 '${RELAY_REMOTE_DIR}/tokens' '${RELAY_REMOTE_DIR}/hosts.d' 2>/dev/null || true
  "

  # Deploy/update shared board-relay CLI (only if absent or owned by current SSH user)
  ssh_ctl "$RELAY_SSH_HOST" "
    if [ ! -e '${RELAY_REMOTE_DIR}/board-relay' ] || [ -O '${RELAY_REMOTE_DIR}/board-relay' ]; then
      cat > '${RELAY_REMOTE_DIR}/board-relay.tmp' && chmod 755 '${RELAY_REMOTE_DIR}/board-relay.tmp' && mv -f '${RELAY_REMOTE_DIR}/board-relay.tmp' '${RELAY_REMOTE_DIR}/board-relay'
    else
      cat >/dev/null
    fi
  " < "$RELAY_CLIENT_PY"

  # Deploy/update shared multi-host hdc wrapper (only if absent or owned by current SSH user)
  ssh_ctl "$RELAY_SSH_HOST" "
    if [ ! -e '${RELAY_REMOTE_DIR}/hdc' ] || [ -O '${RELAY_REMOTE_DIR}/hdc' ]; then
      cat > '${RELAY_REMOTE_DIR}/hdc.tmp' && chmod 755 '${RELAY_REMOTE_DIR}/hdc.tmp' && mv -f '${RELAY_REMOTE_DIR}/hdc.tmp' '${RELAY_REMOTE_DIR}/hdc'
    else
      cat >/dev/null
    fi
  " < "$HDC_WRAPPER_SH"

  # Optionally copy server-local hdc binary + libusb_shared.so into shared hdc-bin/
  if [ -n "${RELAY_REMOTE_HDC_SRC:-}" ]; then
    ssh_ctl "$RELAY_SSH_HOST" "
      umask 022
      if [ -d '${RELAY_REMOTE_HDC_SRC}' ] && [ -x '${RELAY_REMOTE_HDC_SRC}/hdc' ]; then
        mkdir -p '${RELAY_REMOTE_DIR}/hdc-bin'
        chmod 755 '${RELAY_REMOTE_DIR}/hdc-bin' 2>/dev/null || true
        if [ ! -x '${RELAY_REMOTE_DIR}/hdc-bin/hdc' ]; then
          cp -f '${RELAY_REMOTE_HDC_SRC}/hdc' '${RELAY_REMOTE_DIR}/hdc-bin/hdc'
          chmod 755 '${RELAY_REMOTE_DIR}/hdc-bin/hdc'
        fi
        if [ -f '${RELAY_REMOTE_HDC_SRC}/libusb_shared.so' ] && [ ! -f '${RELAY_REMOTE_DIR}/hdc-bin/libusb_shared.so' ]; then
          cp -f '${RELAY_REMOTE_HDC_SRC}/libusb_shared.so' '${RELAY_REMOTE_DIR}/hdc-bin/libusb_shared.so'
          chmod 755 '${RELAY_REMOTE_DIR}/hdc-bin/libusb_shared.so'
        fi
      fi
    "
  fi

  # Deploy THIS host's per-port bearer token (owned by this SSH user inside sticky tokens/)
  ssh_ctl "$RELAY_SSH_HOST" "
    cat > '${RELAY_REMOTE_DIR}/tokens/${RELAY_PORT}.token.tmp' && \
    chmod 644 '${RELAY_REMOTE_DIR}/tokens/${RELAY_PORT}.token.tmp' && \
    mv -f '${RELAY_REMOTE_DIR}/tokens/${RELAY_PORT}.token.tmp' '${RELAY_REMOTE_DIR}/tokens/${RELAY_PORT}.token'
  " < "$token_file"

  # Register THIS host's fixed port pair and sharer-maintained device description in sticky hosts.d/
  local safe_alias="${RELAY_HOST_ALIAS//[^A-Za-z0-9._-]/_}"
  local device_desc
  device_desc="$(read_device_desc)"
  device_desc="${device_desc//$'\t'/ }"
  device_desc="${device_desc//$'\n'/ | }"
  printf '# host_alias\towner\thdc_port\trelay_port\tdevice_desc\n%s\t%s\t%s\t%s\t%s\n' \
    "$safe_alias" "$RELAY_HOST_OWNER" "$RELAY_HDC_PORT" "$RELAY_PORT" "$device_desc" \
  | ssh_ctl "$RELAY_SSH_HOST" "
      cat > '${RELAY_REMOTE_DIR}/hosts.d/${safe_alias}.tsv.tmp' && \
      chmod 644 '${RELAY_REMOTE_DIR}/hosts.d/${safe_alias}.tsv.tmp' && \
      mv -f '${RELAY_REMOTE_DIR}/hosts.d/${safe_alias}.tsv.tmp' '${RELAY_REMOTE_DIR}/hosts.d/${safe_alias}.tsv'
    "

  # Deploy/update server-side team README if absent or owned by this SSH user
  if [ -r "$SERVER_USAGE_MD" ]; then
    ssh_ctl "$RELAY_SSH_HOST" "
      if [ ! -e '${RELAY_REMOTE_DIR}/README.md' ] || [ -O '${RELAY_REMOTE_DIR}/README.md' ]; then
        cat > '${RELAY_REMOTE_DIR}/README.md.tmp' && chmod 644 '${RELAY_REMOTE_DIR}/README.md.tmp' && mv -f '${RELAY_REMOTE_DIR}/README.md.tmp' '${RELAY_REMOTE_DIR}/README.md'
      else
        cat >/dev/null
      fi
    " < "$SERVER_USAGE_MD"
  fi
}

cmd_init() {
  local force=0
  if [ "${1:-}" = "--force" ]; then
    force=1
  fi
  mkdir -p "$(dirname "$CONFIG_FILE")"
  chmod 700 "$(dirname "$CONFIG_FILE")"
  if [ -e "$CONFIG_FILE" ] && [ "$force" -ne 1 ]; then
    echo "Config already exists: $CONFIG_FILE (pass --force to overwrite)"
  else
    cp "$HOST_ENV_EXAMPLE" "$CONFIG_FILE"
    chmod 600 "$CONFIG_FILE"
    echo "Created config template: $CONFIG_FILE"
  fi
  cat <<EOF

Next steps:
1. Edit ${CONFIG_FILE}:
   - Set RELAY_SSH_HOST to your build server SSH alias (e.g. build-server)
   - Pick an unused fixed port pair on the server (e.g. RELAY_HDC_PORT=18730, RELAY_PORT=18732)
   - Set RELAY_STAGE_DIR (on WSL2, use e.g. /mnt/e/hdc-stage to avoid bloating ext4.vhdx)
2. Ensure passwordless SSH works to RELAY_SSH_HOST (see examples/ssh_config.example).
3. Start sharing your board:
   ${BASH_SOURCE[0]} start
EOF
}

cmd_start() {
  load_config
  require_ssh_host
  ensure_tunnel
  sync_remote
  echo "HDC relay active on ${RELAY_SSH_HOST}: direct HDC=127.0.0.1:${RELAY_HDC_PORT}, staging relay=127.0.0.1:${RELAY_PORT}"
  ssh_ctl "$RELAY_SSH_HOST" "
    '${RELAY_REMOTE_DIR}/board-relay' hosts
    echo '--- Relay status (port ${RELAY_PORT}) ---'
    '${RELAY_REMOTE_DIR}/board-relay' -p '${RELAY_PORT}' status
  "
}

cmd_status() {
  load_config
  require_ssh_host
  if relay_is_running; then
    echo "Local relay daemon: RUNNING (pid=$(cat "${RELAY_STATE_DIR}/relay.pid"), 127.0.0.1:${RELAY_PORT}, stage=${RELAY_STAGE_DIR})"
  else
    echo "Local relay daemon: STOPPED"
  fi
  if ssh_ctl -O check "$RELAY_SSH_HOST" 2>&1; then
    ssh_ctl "$RELAY_SSH_HOST" "
      ss -tln 2>/dev/null | grep -E ':(${RELAY_HDC_PORT}|${RELAY_PORT}) ' || echo 'WARNING: forwarded ports not listening'
      '${RELAY_REMOTE_DIR}/board-relay' hosts || true
      echo '--- Relay status (port ${RELAY_PORT}) ---'
      '${RELAY_REMOTE_DIR}/board-relay' -p '${RELAY_PORT}' status || true
    "
  else
    echo "SSH ControlMaster is NOT running for ${RELAY_SSH_HOST}."
    return 1
  fi
}

cmd_stop() {
  load_config
  require_ssh_host
  if ssh_ctl -O check "$RELAY_SSH_HOST" >/dev/null 2>&1; then
    ssh_ctl -O exit "$RELAY_SSH_HOST"
    echo "Closed SSH reverse tunnels (${RELAY_HDC_PORT}, ${RELAY_PORT}) on ${RELAY_SSH_HOST}."
  else
    echo "SSH ControlMaster is already stopped (${RELAY_SSH_HOST})."
  fi
  stop_relay_daemon
}

cmd_sync() {
  load_config
  require_ssh_host
  ensure_tunnel
  sync_remote
  echo "Synced host '${RELAY_HOST_ALIAS}' (HDC=${RELAY_HDC_PORT}, relay=${RELAY_PORT}) to ${RELAY_SSH_HOST}:${RELAY_REMOTE_DIR}"
}

cmd_set_desc() {
  [ $# -ge 1 ] || die "Usage: hdc-relay-host.sh set-desc \"<device description>\""
  load_config
  mkdir -p "$RELAY_STATE_DIR"
  chmod 700 "$RELAY_STATE_DIR"
  printf '%s\n' "$*" > "${RELAY_STATE_DIR}/device.desc"
  echo "Updated device description: ${RELAY_STATE_DIR}/device.desc"
  if [ -n "${RELAY_SSH_HOST:-}" ] && ssh_ctl -O check "$RELAY_SSH_HOST" >/dev/null 2>&1; then
    sync_remote
    echo "Synced updated device description to ${RELAY_SSH_HOST}."
  fi
}

cmd_hosts() {
  load_config
  require_ssh_host
  ssh_ctl "$RELAY_SSH_HOST" "'${RELAY_REMOTE_DIR}/board-relay' hosts"
}

cmd_clean() {
  load_config
  ensure_relay_daemon
  python3 "$RELAY_CLIENT_PY" \
    --host 127.0.0.1 \
    --port "$RELAY_PORT" \
    --token-file "${RELAY_STATE_DIR}/token" \
    clean "$@"
}

cmd_log() {
  load_config
  local lines="${1:-80}"
  if [ -f "${RELAY_STATE_DIR}/relay.log" ]; then
    tail -n "$lines" "${RELAY_STATE_DIR}/relay.log"
  else
    echo "(no log yet: ${RELAY_STATE_DIR}/relay.log)"
  fi
}

case "$SUBCMD" in
  init)        cmd_init "$@" ;;
  start)       cmd_start "$@" ;;
  status)      cmd_status "$@" ;;
  stop)        cmd_stop "$@" ;;
  sync)        cmd_sync "$@" ;;
  set-desc)    cmd_set_desc "$@" ;;
  hosts)       cmd_hosts "$@" ;;
  clean)       cmd_clean "$@" ;;
  log)         cmd_log "$@" ;;
  -h|--help|help) usage ;;
  *)           die "Unknown subcommand: $SUBCMD (run with --help)" ;;
esac
