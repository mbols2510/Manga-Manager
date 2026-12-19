#!/bin/sh
# Regenerates requirements.lock and requirements-dev.lock (hashed, all platforms) from requirements.txt and
# requirements-dev.txt. Run it after editing either file, and on every Dependabot branch (Dependabot only edits the .txt
# files). Uses the local uv when it is the pinned version, otherwise Docker. UV_VERSION must match .github/workflows/ci.yml,
# whose "lock files are up to date" job fails when the committed locks differ from this script's output.
set -eu
UV_VERSION="0.14.0"
cd "$(dirname "$0")/.."

COMPILE='
uv pip compile -q requirements.txt --generate-hashes --python-version 3.12 --universal -o requirements.lock &&
uv pip compile -q requirements.txt requirements-dev.txt -c requirements.lock --generate-hashes --python-version 3.12 --universal -o requirements-dev.lock'

if command -v uv >/dev/null 2>&1 && [ "$(uv --version | cut -d' ' -f2)" = "$UV_VERSION" ]; then
  sh -c "$COMPILE"
else
  docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -e PIP_ROOT_USER_ACTION=ignore -e PATH=/tmp/.local/bin:/usr/local/bin:/usr/bin:/bin \
    -v "$PWD":/w -w /w python:3.12-slim \
    sh -c "pip install -q --user uv==$UV_VERSION 2>&1 | grep -v notice; $COMPILE"
fi
echo "requirements.lock and requirements-dev.lock updated"
