# syntax=docker/dockerfile:1
#
# Manga Manager 4.4.0 (FastAPI + uvicorn). Runtime: python:3.12-slim, amd64 and arm64.
#
# Nothing in this file RUNs under emulation: the multi-arch (amd64 + arm64) image is built on an amd64 runner and every
# step that would execute arm64 code under qemu (pip install, apt-get) is done natively instead:
#   deps   - pip downloads the wheels *for the target platform* (no install scripts run, no compiling), unpacked into a
#            folder that the final image copies in
#   assets - fonts and time zone data are plain files, the same on every architecture
# so the arm64 build is only COPY steps, as fast as the amd64 one. Layer order: slow-changing parts first
# (fonts, dependencies), the application last.

# ---------------------------------------------------------------- dependencies for the target platform
FROM --platform=$BUILDPLATFORM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS deps
ARG TARGETARCH
WORKDIR /w
# requirements.lock = requirements.txt + all transitive dependencies with hashes. Regenerate after editing requirements.txt:
#   uv pip compile requirements.txt --generate-hashes --python-version 3.12 --universal -o requirements.lock
#   uv pip compile requirements.txt requirements-dev.txt -c requirements.lock --generate-hashes --python-version 3.12 --universal -o requirements-dev.lock
COPY requirements.lock .
RUN --mount=type=cache,target=/root/.cache/pip \
    case "${TARGETARCH:-amd64}" in \
      arm64) arch=aarch64 ;; \
      amd64) arch=x86_64 ;; \
      *) echo "unsupported architecture ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && pip install --no-compile --target /out --only-binary=:all: --python-version 3.12 --implementation cp --abi cp312 \
      --platform "manylinux_2_28_${arch}" --platform "manylinux_2_17_${arch}" --platform "manylinux2014_${arch}" \
      --require-hashes -r requirements.lock \
 && rm -rf /out/bin

# ---------------------------------------------------------------- fonts + tzdata (architecture independent files)
# fonts-noto-cjk / fonts-dejavu-core: generated EPUB covers with Japanese, Chinese, Korean, Cyrillic or Greek titles
FROM --platform=$BUILDPLATFORM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS assets
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata fonts-noto-cjk fonts-dejavu-core

# ---------------------------------------------------------------- the image
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

LABEL org.opencontainers.image.title="manga-manager" \
      org.opencontainers.image.description="Suwayomi to Kavita mover, double-chapter finder, collection manager and CBZ editor in one dashboard" \
      org.opencontainers.image.source="https://github.com/mbols2510/Manga-Manager"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PUID=1000 \
    PGID=1000 \
    UMASK=022 \
    TZ=Etc/UTC \
    MANGA_MANAGER_CONFIG=/config/config.yml \
    MM_DATA_DIR=/data
# PUID/PGID/UMASK: the entrypoint drops to this user (it refuses 0) and files get this mask (compose.yaml sets 002).
# MANGA_MANAGER_CONFIG: only read by the 3.x import (import-v3); the frames folder is /config/frames.
# MM_DATA_DIR: the restorable trash (/data/trash) and the CBZ editor scratch folder. Logs go to stdout.
# Other variables (DATABASE_URL, KAVITA_*, SUWAYOMI_*, LOG_LEVEL, FORWARDED_ALLOW_IPS, ...): .env.example

COPY --from=assets /usr/share/fonts /usr/share/fonts
COPY --from=assets /usr/share/zoneinfo /usr/share/zoneinfo

WORKDIR /app
COPY --from=deps /out /usr/local/lib/python3.12/site-packages

COPY manga_manager ./manga_manager
COPY alembic.ini ./alembic.ini
COPY config.example.yml /app/config.example.yml
COPY --chmod=755 docker/entrypoint.sh /entrypoint.sh

VOLUME ["/config", "/data"]
EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4)" || exit 1

ENTRYPOINT ["/entrypoint.sh"]
# `serve-v4` (the 4.x dashboard and jobs) is the default. `serve-legacy` starts the 3.x code for a rollback (it reads
# /config/config.yml and the `public` tables); see the README, "Migrating from 3.6.3".
CMD ["serve-v4"]
