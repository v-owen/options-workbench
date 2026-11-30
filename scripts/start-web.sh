#!/usr/bin/env bash
# Start: the local web UI for building vol surfaces from a ticker input box.
#
# Usage: ./start-web.sh [PORT]
#   ./start-web.sh          # http://127.0.0.1:8000 (opens your browser)
#   ./start-web.sh 9000
#
# For live HK (futu source) install the optional extra (`uv sync --extra futu`)
# and bring up the OpenD tunnel. Without it the UI still runs on yfinance and
# shows futu as unavailable. Open the tunnel with: ./scripts/futu_tunnel.sh open
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
PORT="${1:-${PORT:-8000}}"

echo "==> vol-surface web UI on http://127.0.0.1:${PORT}  (Ctrl-C to stop)"
exec "$PY" -c "from vol_surface.web import run; run(port=${PORT})"
