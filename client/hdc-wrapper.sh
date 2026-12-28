#!/usr/bin/env bash
# Multi-host safe OpenHarmony HDC wrapper for shared build servers.
#
# - Never hardcodes a single default host machine: requires `-p <port>`,
#   `--port <port>`, `-s 127.0.0.1:<port>`, or `OHOS_HDC_SERVER_PORT=<port>`.
# - Rejects reserved default port 8710 to avoid colliding with existing server
#   HDC daemons.
# - Blocks destructive server-lifecycle subcommands (`kill`, `start`) so callers
#   cannot accidentally terminate a host workstation's USB HDC daemon.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
RELAY_DIR="${HDC_RELAY_DIR:-$SCRIPT_DIR}"
HDC_BIN="${HDC_RELAY_HDC_BIN:-${RELAY_DIR}/hdc-bin/hdc}"

if [ ! -x "$HDC_BIN" ]; then
  # Fall back to an hdc binary in PATH if not bundled in hdc-bin/
  for cand in $(type -aP hdc 2>/dev/null || true); do
    if [ "$(readlink -f "$cand")" != "$(readlink -f "${BASH_SOURCE[0]}")" ]; then
      HDC_BIN="$cand"
      break
    fi
  done
fi

show_hosts() {
  if [ -x "${RELAY_DIR}/board-relay" ]; then
    "${RELAY_DIR}/board-relay" hosts >&2
  else
    cat "${RELAY_DIR}/hosts.d"/*.tsv 2>/dev/null >&2 || true
  fi
}

case "${1:-}" in
  hosts|ports)
    if [ -x "${RELAY_DIR}/board-relay" ]; then
      "${RELAY_DIR}/board-relay" hosts
    else
      cat "${RELAY_DIR}/hosts.d"/*.tsv 2>/dev/null || echo "No hosts registered."
    fi
    exit 0
    ;;
  -h|--help|help|-v|version)
    [ -x "$HDC_BIN" ] || { echo "ERROR: hdc binary not found at $HDC_BIN" >&2; exit 1; }
    exec "$HDC_BIN" "$@"
    ;;
  "")
    echo "Usage: $(basename "$0") -p <port> <hdc-args...>  (or set OHOS_HDC_SERVER_PORT=<port>, or -s 127.0.0.1:<port>)" >&2
    echo "       $(basename "$0") hosts                  (list registered shared host ports and live status)" >&2
    echo "" >&2
    show_hosts
    exit 2
    ;;
esac

[ -x "$HDC_BIN" ] || { echo "ERROR: hdc binary not found at $HDC_BIN" >&2; exit 1; }

# Parse optional wrapper port flag (-p <port> / --port <port> / --port=<port>) or native -s <addr:port>
PORT=""
EXPLICIT_S=""
FWD_ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --port)
      [ $# -ge 2 ] || { echo "ERROR: --port requires a port number" >&2; exit 2; }
      PORT="$2"
      shift 2
      ;;
    --port=*)
      PORT="${1#--port=}"
      shift
      ;;
    -p)
      if [ $# -ge 2 ] && [[ "$2" =~ ^[0-9]+$ ]]; then
        PORT="$2"
        shift 2
      else
        FWD_ARGS+=("$1")
        shift
      fi
      ;;
    -s)
      [ $# -ge 2 ] || { echo "ERROR: -s requires [ip:]port" >&2; exit 2; }
      EXPLICIT_S="$2"
      FWD_ARGS+=("$1" "$2")
      shift 2
      ;;
    *)
      FWD_ARGS+=("$1")
      shift
      ;;
  esac
done

# Resolve effective port (explicit -s > -p/--port > OHOS_HDC_SERVER_PORT; NO hardcoded host default!)
if [ -n "$EXPLICIT_S" ]; then
  EFF_PORT="${EXPLICIT_S##*:}"
elif [ -n "$PORT" ]; then
  EFF_PORT="$PORT"
elif [ -n "${OHOS_HDC_SERVER_PORT:-}" ]; then
  EFF_PORT="$OHOS_HDC_SERVER_PORT"
else
  echo "ERROR: No target HDC host port specified (shared hdc does not default to a single machine)." >&2
  echo "Specify -p <port>, -s 127.0.0.1:<port>, or export OHOS_HDC_SERVER_PORT=<port>." >&2
  echo "" >&2
  show_hosts
  echo "" >&2
  echo "Example: $(basename "$0") -p 18710 list targets -v" >&2
  exit 2
fi

if [[ ! "$EFF_PORT" =~ ^[0-9]+$ ]] || [ "$EFF_PORT" -lt 1024 ] || [ "$EFF_PORT" -gt 65535 ]; then
  echo "ERROR: Invalid HDC port '$EFF_PORT' (expected 1024..65535)." >&2
  exit 2
fi
if [ "$EFF_PORT" -eq 8710 ]; then
  echo "ERROR: Port 8710 is reserved; pick a shared host port (run '$(basename "$0") hosts')." >&2
  exit 2
fi

# Block destructive server lifecycle subcommands on shared reverse tunnels.
prev=""
for arg in "${FWD_ARGS[@]}"; do
  if [ "$prev" = "-t" ] || [ "$prev" = "-s" ]; then
    prev=""
    continue
  fi
  case "$arg" in
    -t|-s) prev="$arg"; continue ;;
    -*) continue ;;
    kill|start)
      echo "ERROR: 'hdc $arg' is disabled on shared port $EFF_PORT (would stop the host's USB HDC server)." >&2
      exit 2
      ;;
    *)
      break
      ;;
  esac
done

export OHOS_HDC_SERVER_PORT="$EFF_PORT"
if [ -n "$EXPLICIT_S" ]; then
  exec "$HDC_BIN" "${FWD_ARGS[@]}"
else
  exec "$HDC_BIN" -s "127.0.0.1:$EFF_PORT" "${FWD_ARGS[@]}"
fi
