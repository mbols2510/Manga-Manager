#!/bin/sh
# Smoke test of a built image: version, migrations on a fresh Postgres, /health. Usage: smoke.sh <image>
set -eu
image="$1"
docker run --rm "$image" --version
docker run -d --name pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=mm postgres:16-alpine
until docker exec pg pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
docker run -d --name mm --link pg -e DATABASE_URL=postgresql://postgres:test@pg:5432/mm \
  -e ADMIN_USERNAME=admin -e ADMIN_PASSWORD=smoke-test-pw "$image"
ok=0
for i in $(seq 1 40); do
  if docker exec mm python -c "import urllib.request,sys; sys.exit(0 if b'ok' in urllib.request.urlopen('http://127.0.0.1:8080/health').read() else 1)"; then ok=1; break; fi
  sleep 2
done
docker logs mm | tail -20
test "$ok" = 1
