# syntax=docker/dockerfile:1

# ---- builder: resolve dependencies into a virtualenv ----
# Kept out of the final image so only the venv + source ship.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Install dependencies only (no dev tools or optional Futu extra). The project
# itself is imported from /app/src at runtime (PYTHONPATH), which keeps the
# static/ UI files next to web.py.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

# ---- runtime ----
FROM python:3.12-slim

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv
COPY . .

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH="/app/src" \
    PYTHONUNBUFFERED=1

EXPOSE 8000

# Web UI bound to 0.0.0.0 so it's reachable outside the container.
CMD ["python", "-c", "from vol_surface.web import run; run(host='0.0.0.0', port=8000, open_browser=False)"]
