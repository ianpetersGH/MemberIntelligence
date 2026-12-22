#!/usr/bin/env bash
# Reproducible local Chromium leg. Never export MIP_PG_DSN, MIP_PG_MIGRATE_DSN,
# MIP_DATABASE_URL, or DATABASE_URL into a shell that will run pytest: the store harness
# resets the target schema, and an exported live DSN previously destroyed live data.
set -euo pipefail

container_name=${MIP_TEST_BROWSER_CONTAINER:-mip-ci-browser}
port=${MIP_TEST_BROWSER_PORT:-55998}
database=mip_test
dsn="postgresql://mip:mip@127.0.0.1:${port}/${database}"
started=0

cleanup() {
    local status=$?
    if (( started )); then
        docker rm -f "$container_name" >/dev/null 2>&1 || true
    fi
    exit "$status"
}
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || {
    echo "test-browser: Docker is required" >&2
    exit 1
}

docker run -d --rm --name "$container_name" \
    -e POSTGRES_USER=mip \
    -e POSTGRES_PASSWORD=mip \
    -e POSTGRES_DB="$database" \
    -p "${port}:5432" \
    postgres:16 >/dev/null
started=1

ready=0
for ((attempt = 1; attempt <= 60; attempt++)); do
    if docker exec "$container_name" pg_isready -U mip -d "$database" >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 1
done
if (( ! ready )); then
    docker logs "$container_name" >&2 || true
    echo "test-browser: Postgres did not become ready" >&2
    exit 1
fi

uv run playwright install --with-deps chromium

# The DSNs are inline on this one pytest command; they are intentionally never exported.
browser_tests=(
    packages/store/tests/test_workbench_browser.py
    packages/assembler/tests/test_dossier_browser.py
)

test_status=0
MIP_PG_DSN="$dsn" \
MIP_PG_MIGRATE_DSN="$dsn" \
MIP_DESTRUCTIVE_TEST_DATABASE="$database" \
uv run pytest -q "${browser_tests[@]}" -v "$@" || test_status=$?
exit "$test_status"
