#!/usr/bin/env bash
# Start: launch Jupyter Lab in the project folder.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> starting Jupyter Lab in $ROOT"
cd "$ROOT"
exec uv run --extra notebook jupyter lab --notebook-dir "$ROOT"
