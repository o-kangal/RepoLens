# API image. Built from the repository root: docker build -f backend/Dockerfile .
FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# git clones the repositories to index. The upgrade takes Debian fixes published since the base
# image was built (Grype in CI); drop it once a newer base image carries them.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends --only-upgrade \
        libc-bin libc6 libssl3t64 login.defs openssl openssl-provider-legacy passwd \
    && apt-get install --yes --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --create-home --shell /usr/sbin/nologin repolens

WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv sync --locked --no-dev

COPY backend/alembic.ini ./
COPY backend/migrations ./migrations
COPY backend/repolens ./repolens

USER repolens
EXPOSE 8000
# Migrations run on every start; Alembic skips the ones already applied.
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn repolens.main:app --host 0.0.0.0 --port 8000"]
