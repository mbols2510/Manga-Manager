# syntax=docker/dockerfile:1
#
# Nothing in this file RUNs under emulation: the multi-arch (amd64 + arm64) image is built on an amd64 runner and every
# step that would execute arm64 code under qemu (pip install, apt-get) is done natively instead:
#   deps   - pip downloads the wheels *for the target platform* (no install scripts run, no compiling), unpacked into a
#            folder that the final image copies in
#   assets - fonts and time zone data are plain files, the same on every architecture
# so the arm64 build is only COPY steps, as fast as the amd64 one. Layer order: slow-changing parts first
# (fonts, dependencies), the application last.

# ---------------------------------------------------------------- dependencies for the target platform
FROM --platform=$BUILDPLATFORM python:3.12-slim AS deps
ARG TARGETARCH
WORKDIR /w
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    case "${TARGETARCH:-amd64}" in \
      arm64) arch=aarch64 ;; \
      amd64) arch=x86_64 ;; \
      *) echo "unsupported architecture ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && pip install --no-compile --target /out --only-binary=:all: --python-version 3.12 --implementation cp --abi cp312 \
      --platform "manylinux_2_28_${arch}" --platform "manylinux_2_17_${arch}" --platform "manylinux2014_${arch}" \
      -r requirements.txt \
 && rm -rf /out/bin

# ---------------------------------------------------------------- fonts + tzdata (architecture independent files)
# fonts-noto-cjk / fonts-dejavu-core: generated EPUB covers with Japanese, Chinese, Korean, Cyrillic or Greek titles
FROM --platform=$BUILDPLATFORM python:3.12-slim AS assets
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata fonts-noto-cjk fonts-dejavu-core

# ---------------------------------------------------------------- the image
FROM python:3.12-slim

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
# 4.x is the default. `serve-legacy` starts the 3.x code (rollback); see README.
CMD ["serve-v4"]
