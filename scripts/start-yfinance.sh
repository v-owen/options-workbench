#!/usr/bin/env bash
# Start: build an IV surface from the free/delayed yfinance feed.
# Usage: ./start-yfinance.sh [TICKER]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
TICKER="${1:-SPY}"

echo "==> building IV surface for $TICKER (source: yfinance)"
exec "$PY" "$ROOT/demo.py" "$TICKER"
