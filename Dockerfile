# syntax=docker/dockerfile:1

FROM python:3.14-slim-trixie@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76 AS base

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

# Preserve each wheel path and its exact bytes. Share storage only between
# identical, root-owned package assets that the runtime user cannot modify.
RUN --network=none python - <<'PY'
import filecmp
import os
from pathlib import Path

assets = {}
for path in sorted(Path("/app/.venv").rglob("*")):
    if path.suffix not in {".onnx", ".png", ".json"} or path.is_symlink() or not path.is_file():
        continue
    info = path.stat()
    if info.st_size < 65536 or info.st_uid != 0 or info.st_mode & 0o022:
        continue
    key = (info.st_size, info.st_gid, info.st_mode)
    original = assets.setdefault(key, path)
    if original != path and filecmp.cmp(original, path, shallow=False):
        path.unlink()
        os.link(original, path)
PY

FROM base AS runtime

ENV PATH="/app/.venv/bin:${PATH}"

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app

# The application runs from its own environment and never installs packages.
RUN --network=none python -m pip uninstall --yes pip \
    && python -c "import shutil, sysconfig; shutil.rmtree(sysconfig.get_path('stdlib') + '/ensurepip')"

# No program in the image may gain root rights through setuid or setgid.
RUN --network=none find / -xdev -perm /6000 -type f -exec chmod a-s {} +

WORKDIR /app

# Non-editable installation includes the src-layout package and its metadata.
COPY --from=builder /app/.venv /app/.venv
COPY config/ ./config/

# The only folders the application writes to: downloaded models, uploads and cached answers.
RUN --network=none install --directory --owner=10001 --group=10001 --mode=0750 \
    data/models data/state data/cache

USER 10001:10001

EXPOSE 8000

CMD ["uvicorn", "verikyb.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

# The default build, for Dev and QA: the UI on $PORT with the API private behind it, and the demo's
# records, which every environment but production needs. For production, build `--target runtime`.
FROM runtime AS demo

COPY data/fixtures/ ./data/fixtures/
COPY deploy/container/serve.py /opt/verikyb/serve.py

CMD ["python", "-I", "/opt/verikyb/serve.py"]
