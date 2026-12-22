#!/usr/bin/env bash
# Destructive bridge integration leg. Both databases are throwaway, reserved test targets;
# DSNs and acknowledgements exist only for the one pytest process below.
set -euo pipefail

primary_container=${MIP_BRIDGE_PRIMARY_CONTAINER:-mip-bridge-primary-test}
retrieval_container=${MIP_BRIDGE_RETRIEVAL_CONTAINER:-mip-bridge-retrieval-test}
primary_port=${MIP_BRIDGE_PRIMARY_PORT:-56003}
retrieval_port=${MIP_BRIDGE_RETRIEVAL_PORT:-56004}
primary_database=mip_test_bridge
retrieval_database=mip_retrieval_test_bridge
primary_dsn="postgresql://mip:mip@127.0.0.1:${primary_port}/${primary_database}"
retrieval_dsn="postgresql://mip:mip@127.0.0.1:${retrieval_port}/${retrieval_database}"
started_primary=0
started_retrieval=0

cleanup() {
    local status=$?
    if (( started_primary )); then
        docker rm -f "$primary_container" >/dev/null 2>&1 || true
    fi
    if (( started_retrieval )); then
        docker rm -f "$retrieval_container" >/dev/null 2>&1 || true
    fi
    exit "$status"
}
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || {
    echo "test-bridge-postgres: Docker is required" >&2
    exit 1
}

docker run -d --rm --name "$primary_container" \
    -e POSTGRES_USER=mip -e POSTGRES_PASSWORD=mip -e POSTGRES_DB="$primary_database" \
    -p "${primary_port}:5432" postgres:16 >/dev/null
started_primary=1
docker run -d --rm --name "$retrieval_container" \
    -e POSTGRES_USER=mip -e POSTGRES_PASSWORD=mip -e POSTGRES_DB="$retrieval_database" \
    -p "${retrieval_port}:5432" postgres:16 >/dev/null
started_retrieval=1

for target in "$primary_container:mip:$primary_database" \
              "$retrieval_container:mip:$retrieval_database"; do
    IFS=: read -r container user database <<<"$target"
    ready=0
    for ((attempt = 1; attempt <= 60; attempt++)); do
        if docker exec "$container" pg_isready -U "$user" -d "$database" >/dev/null 2>&1; then
            ready=1
            break
        fi
        sleep 1
    done
    if (( ! ready )); then
        docker logs "$container" >&2 || true
        echo "test-bridge-postgres: Postgres did not become ready" >&2
        exit 1
    fi
done

MIP_PG_DSN="$primary_dsn" \
MIP_PG_MIGRATE_DSN="$primary_dsn" \
MIP_DESTRUCTIVE_TEST_DATABASE="$primary_database" \
MIP_RETRIEVAL_PG_DSN="$retrieval_dsn" \
MIP_RETRIEVAL_PG_MIGRATE_DSN="$retrieval_dsn" \
MIP_DESTRUCTIVE_RETRIEVAL_TEST_DATABASE="$retrieval_database" \
env -u MIP_LLM_GATEWAY_API_KEY -u OPENROUTER_API_KEY \
    uv run pytest -q packages/store/tests/test_bridge_retrieval_postgres.py "$@"
