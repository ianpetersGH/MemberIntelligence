#!/usr/bin/env bash
# Dedicated local Postgres leg for issue #465 retrieval migrations.  Primary MIP_PG_*
# names are explicitly removed so this path can only use retrieval authority.
set -euo pipefail

container_name=${MIP_RETRIEVAL_TEST_POSTGRES_CONTAINER:-mip-retrieval-ci-verify}
port=${MIP_RETRIEVAL_TEST_POSTGRES_PORT:-56001}
database=mip_retrieval_test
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
    echo "test-retrieval-postgres: Docker is required" >&2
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
    echo "test-retrieval-postgres: Postgres did not become ready" >&2
    exit 1
fi

MIP_RETRIEVAL_PG_DSN="$dsn" \
MIP_RETRIEVAL_PG_MIGRATE_DSN="$dsn" \
MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE="$database" \
env -u MIP_PG_DSN -u MIP_PG_MIGRATE_DSN -u MIP_DESTRUCTIVE_TEST_DATABASE \
    -u MIP_DATABASE_URL -u DATABASE_URL \
    uv run pytest -q \
    packages/store/tests/test_retrieval_migration_ddl.py \
    packages/store/tests/test_retrieval_*postgres.py \
    packages/store/tests/test_retrieval_execution_crash.py "$@"
