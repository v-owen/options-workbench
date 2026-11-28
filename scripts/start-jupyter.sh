#!/usr/bin/env bash
# Start: launch Jupyter Lab in the project folder.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
JUPYTER="$ROOT/.venv/bin/jupyter"

echo "==> starting Jupyter Lab in $ROOT"
exec "$JUPYTER" lab --notebook-dir "$ROOT"
