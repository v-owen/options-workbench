#!/usr/bin/env bash
# SSH tunnel to the Futu OpenD API running on the host that holds the Futu login.
#
# OpenD listens on 127.0.0.1:11111 and is not exposed to the network, so we
# forward a local port over SSH. Idempotent: opening twice is a no-op.
#
# Usage: ./futu_tunnel.sh [open|close|status]
set -euo pipefail

# Load a local, gitignored .env if present so FUTU_HOST / FUTU_USER stay private.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -f "${ROOT}/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "${ROOT}/.env"
  set +a
fi

REMOTE_USER="${FUTU_USER:-}"
REMOTE_HOST="${FUTU_HOST:-}"
REMOTE_PORT="${FUTU_PORT:-11111}"
LOCAL_PORT="${FUTU_LOCAL_PORT:-11111}"

if [ -z "${REMOTE_HOST}" ] || [ -z "${REMOTE_USER}" ]; then
  echo "Missing FUTU_USER / FUTU_HOST. Copy .env.example to .env and fill them in." >&2
  exit 1
fi

TAG="futu-tunnel-${LOCAL_PORT}"
MATCH="ssh.*-L ${LOCAL_PORT}:127.0.0.1:${REMOTE_PORT}"

is_open() { lsof -nP -iTCP:"${LOCAL_PORT}" -sTCP:LISTEN >/dev/null 2>&1; }

case "${1:-open}" in
  open)
    if is_open; then
      echo "tunnel already open on localhost:${LOCAL_PORT}"
      exit 0
    fi
    echo "==> opening tunnel localhost:${LOCAL_PORT} -> ${REMOTE_HOST}:${REMOTE_PORT}"
    ssh -fN \
      -o ExitOnForwardFailure=yes \
      -o ServerAliveInterval=30 \
      -o ServerAliveCountMax=3 \
      -L "${LOCAL_PORT}:127.0.0.1:${REMOTE_PORT}" \
      "${REMOTE_USER}@${REMOTE_HOST}"
    sleep 1
    if is_open; then
      echo "tunnel open"
    else
      echo "failed to open tunnel" >&2
      exit 1
    fi
    ;;
  close)
    # shellcheck disable=SC2086
    pkill -f "${MATCH}" 2>/dev/null && echo "tunnel closed" || echo "no tunnel running"
    ;;
  status)
    if is_open; then
      echo "tunnel OPEN on localhost:${LOCAL_PORT}"
    else
      echo "tunnel CLOSED"
      exit 1
    fi
    ;;
  *)
    echo "usage: $0 [open|close|status]" >&2
    exit 2
    ;;
esac
