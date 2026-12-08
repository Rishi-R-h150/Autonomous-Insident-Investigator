# One image for all seven shop services and the fault injector.
# Each container picks its app with the uvicorn command in sandbox/compose.yml.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY packages/schemas/pyproject.toml packages/schemas/pyproject.toml
COPY packages/llm/pyproject.toml packages/llm/pyproject.toml
COPY apps/api/pyproject.toml apps/api/pyproject.toml
COPY sandbox/pyproject.toml sandbox/pyproject.toml
RUN uv sync --frozen --no-dev --package aii-sandbox --no-install-workspace

COPY sandbox/src sandbox/src
RUN uv sync --frozen --no-dev --package aii-sandbox

RUN useradd --create-home --uid 1000 app
USER app

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000
