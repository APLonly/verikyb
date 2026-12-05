# syntax=docker/dockerfile:1

FROM python:3.14-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Runtime libraries for the locked native embedding dependencies; no compilers.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends libgomp1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

FROM base AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv

# Raw wheels are verified against uv.lock; neither install RUN may use PyPI.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_HTTP_CONNECT_TIMEOUT=60 \
    UV_HTTP_TIMEOUT=120 \
    UV_HTTP_RETRIES=5

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY deploy/ci/prepare_wheelhouse.py /opt/ci/prepare_wheelhouse.py
RUN --network=none --mount=type=bind,from=dependency_wheels,target=/bundle \
    python /opt/ci/prepare_wheelhouse.py verify --directory /bundle --root /app \
    && uv venv --python /usr/local/bin/python /app/.venv \
    && uv pip sync --python /app/.venv/bin/python --offline --no-index \
        --find-links=/bundle/wheels --require-hashes --only-binary=:all: /bundle/requirements.txt \
    && uv sync --locked --offline --no-dev --no-install-project --python /usr/local/bin/python

COPY src/ ./src/
RUN --network=none uv sync --locked --offline --no-dev --no-editable --python /usr/local/bin/python \
    && .venv/bin/python -c "import uvicorn; from verikyb.api.app import create_app; create_app()"

FROM base AS runtime

ENV PATH="/app/.venv/bin:${PATH}"

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app

WORKDIR /app

# Non-editable installation includes the src-layout package and its metadata.
COPY --from=builder /app/.venv /app/.venv
COPY config/ ./config/

USER 10001:10001

EXPOSE 8000

CMD ["uvicorn", "verikyb.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
