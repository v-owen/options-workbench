#!/usr/bin/env bash
# Start: build an IV surface from the LIVE Futu (Futubull) HK option feed.
#
# Needs the optional Futu extra (`uv sync --extra futu`), Futu OpenD running
# and logged in on the host that holds the login. This script opens the SSH
# tunnel for you, verifies OpenD answers, then builds the surface.
#
# Usage: ./start-futu-live.sh [TICKER] [extra demo.py args...]
#   ./start-futu-live.sh            # HK.00700 (Tencent)
#   ./start-futu-live.sh 9988       # HK.09988 (Alibaba)
#   ./start-futu-live.sh 0700 --type put --max-expiries 4
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
TICKER="${1:-00700}"
shift || true

if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

"$ROOT/scripts/futu_tunnel.sh" open >/dev/null

echo "==> checking Futu OpenD over the tunnel"
if ! "$PY" - <<'PY'
import sys
try:
    from futu import OpenQuoteContext
    ctx = OpenQuoteContext(host="127.0.0.1", port=11111)
    try:
        ret, data = ctx.get_global_state()
    finally:
        ctx.close()
    if ret != 0:
        print(f"OpenD not ready: {data}", file=sys.stderr)
        raise SystemExit(1)
    if not data.get("qot_logined"):
        print("OpenD is up but not logged in; complete the login in its GUI.", file=sys.stderr)
        raise SystemExit(1)
except ImportError:
    print("futu-api missing; run `uv sync --extra futu` in the project root", file=sys.stderr)
    raise SystemExit(1)
except SystemExit:
    raise
except Exception as exc:
    print(f"cannot reach OpenD: {exc}", file=sys.stderr)
    raise SystemExit(1)
PY
then
  echo ""
  echo "Fix: start OpenD on the remote host (FUTU_HOST), e.g."
  echo "  ssh ${FUTU_USER:-<user>}@${FUTU_HOST:-<host>} '~/vscode/futu-mcp/scripts/start-opend-gui.sh'"
  exit 1
fi

echo "==> building IV surface for $TICKER (source: futu live)"
exec "$PY" "$ROOT/demo.py" "$TICKER" --source futu "$@"
