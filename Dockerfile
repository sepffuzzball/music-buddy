# syntax=docker/dockerfile:1

# IMG-01: build the frontend in a Node stage, run in a slim Python stage.
FROM node:24-trixie-slim AS frontend-build
WORKDIR /src/frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# Install Python dependencies into a self-contained venv (non-editable) so the
# runtime stage only needs the venv, the app source and alembic.ini.
FROM python:3.13-slim-trixie AS backend-build

COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock ./
COPY backend/src ./src
COPY backend/alembic.ini ./
RUN uv sync --frozen --no-dev --no-editable

# Runtime image.
FROM python:3.13-slim-trixie AS runtime

ARG VERSION=dev

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:${PATH}" \
    STATIC_DIR=/app/static \
    VERSION=${VERSION}

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        flac \
        libchromaprint-tools \
        rsgain \
    && rm -rf /var/lib/apt/lists/*

# IMG-02: run as UID 1000; the pod securityContext may override UID/GID.
RUN groupadd --gid 1000 musicbuddy \
    && useradd --uid 1000 --gid 1000 --no-create-home --shell /usr/sbin/nologin musicbuddy

WORKDIR /app

COPY --from=backend-build /app/.venv /app/.venv
COPY --from=backend-build /app/alembic.ini /app/alembic.ini
COPY --from=backend-build /app/src /app/src
COPY --from=frontend-build /src/frontend/dist /app/static

USER 1000:1000
EXPOSE 8080

LABEL org.opencontainers.image.title="musicbuddy" \
      org.opencontainers.image.version="${VERSION}"

# IMG-03: one image, `musicbuddy web` (default), `musicbuddy worker`, `musicbuddy migrate`.
ENTRYPOINT ["musicbuddy"]
CMD ["web"]
