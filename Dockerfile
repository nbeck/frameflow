# SPDX-License-Identifier: Apache-2.0
#
# Two stages: the builder installs the locked dependencies (uv.lock) into /app/.venv with uv,
# and the final stage copies only that virtual environment. uv is not in the final image.
# Both stages must use the same base image tag: the venv's interpreter links to the base
# image's /usr/local/bin/python3.

FROM python:3.14-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Dependency layer: depends only on uv.lock and pyproject.toml, so source-only changes reuse it.
# UV_NO_BUILD=1 fails the build if any dependency would be compiled from source instead of
# installed from a wheel (on every target platform).
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    UV_NO_BUILD=1 uv sync --frozen --no-install-project --no-editable

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

# Project layer: builds and installs frameflow itself (non-editable), without the dev extra.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable


FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN addgroup --system frameflow \
    && adduser --system --ingroup frameflow frameflow

# Writable data directory for the default paths: data/frameflow.db and data/generated (display
# JPEGs) resolve under /app/data. VOLUME comes after the chown so the ownership is kept.
RUN mkdir -p /app/data && chown frameflow:frameflow /app/data
VOLUME /app/data

COPY --from=builder /app/.venv /app/.venv

USER frameflow

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1

CMD ["uvicorn", "frameflow.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
