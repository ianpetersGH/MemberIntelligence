#!/bin/zsh

set -euo pipefail

PROJECT_DIR="${0:A:h}"
CONTAINER_NAME="mip-pg16-workbench-demo"
LOG_DIR="$PROJECT_DIR/.mip/logs"
SECRETS_FILE="$PROJECT_DIR/.launcher-secrets"

cd "$PROJECT_DIR"

for command_name in uv docker openssl; do
  if ! command -v "$command_name" >/dev/null 2>&1; then
    echo "Missing required command: $command_name"
    exit 1
  fi
done

if ! docker info >/dev/null 2>&1; then
  echo "Starting Docker Desktop..."
  open -a Docker
  for _ in {1..60}; do
    docker info >/dev/null 2>&1 && break
    sleep 2
  done
  if ! docker info >/dev/null 2>&1; then
    echo "Docker Desktop did not become ready. Open it manually and try again."
    exit 1
  fi
fi

if [[ ! -f "$SECRETS_FILE" ]]; then
  umask 077
  {
    echo "POSTGRES_PASSWORD=$(openssl rand -hex 32)"
    echo "MIP_WORKBENCH_TOKEN=$(openssl rand -hex 32)"
  } >"$SECRETS_FILE"
fi
chmod 600 "$SECRETS_FILE"
source "$SECRETS_FILE"
: "${POSTGRES_PASSWORD:?launcher secrets missing POSTGRES_PASSWORD}"
: "${MIP_WORKBENCH_TOKEN:?launcher secrets missing MIP_WORKBENCH_TOKEN}"

echo "Starting PostgreSQL..."
if docker container inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
  docker start "$CONTAINER_NAME" >/dev/null
else
  docker run -d \
    --name "$CONTAINER_NAME" \
    -p 127.0.0.1:55432:5432 \
    -e POSTGRES_USER=mip \
    -e POSTGRES_PASSWORD="$POSTGRES_PASSWORD" \
    -e POSTGRES_DB=mip_demo \
    postgres:16 >/dev/null
fi

for _ in {1..30}; do
  docker exec "$CONTAINER_NAME" pg_isready -U mip -d mip_demo >/dev/null 2>&1 && break
  sleep 1
done
if ! docker exec "$CONTAINER_NAME" pg_isready -U mip -d mip_demo >/dev/null 2>&1; then
  echo "PostgreSQL did not become ready."
  exit 1
fi

echo "Installing project dependencies..."
uv sync --frozen

mkdir -p "$PROJECT_DIR/out-demo" "$LOG_DIR"
cat > "$PROJECT_DIR/.mip/workbench-demo.yaml" <<'YAML'
workbench:
  artifact_root: out-demo/
  lease_seconds: 5
  heartbeat_seconds: 1
ladder:
  - name: assemble
    stage_fn_entrypoint: mip_orchestrator.stages:assemble
    semantics: route
llm_profiles:
  default: low
  profiles:
    low: &test_profile
      routing:
        entries:
          - task: research_r2
            chain: [test/local]
    mid: *test_profile
    high: *test_profile
YAML

export MIP_PG_DSN="postgresql://mip:${POSTGRES_PASSWORD}@127.0.0.1:55432/mip_demo"
export MIP_WORKBENCH_TOKEN
export MIP_CONFIG_PATH="$PROJECT_DIR/.mip/workbench-demo.yaml"

echo "Applying database migrations..."
MIP_PG_MIGRATE_DSN="$MIP_PG_DSN" uv run python -c "import mip_store; mip_store.open_store()"

cleanup() {
  trap - INT TERM EXIT
  [[ -n "${SERVER_PID:-}" ]] && kill "$SERVER_PID" 2>/dev/null || true
  [[ -n "${WORKER_PID:-}" ]] && kill "$WORKER_PID" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup INT TERM EXIT

echo "UI DEMO FIXTURE — assemble-only stage, test routing, demo database; not the evaluation pipeline."
echo "Starting GUI and worker..."
uv run mip-workbench \
  --factory mip_orchestrator.evaluation_runtime:build_workbench_application \
  --host 127.0.0.1 --port 8765 >"$LOG_DIR/gui.log" 2>&1 &
SERVER_PID=$!

uv run mip --config "$MIP_CONFIG_PATH" \
  evaluation-worker --loop --poll-seconds 1 >"$LOG_DIR/worker.log" 2>&1 &
WORKER_PID=$!

for _ in {1..30}; do
  curl -fsS http://127.0.0.1:8765/ >/dev/null 2>&1 && break
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "GUI failed to start. See $LOG_DIR/gui.log"
    tail -n 30 "$LOG_DIR/gui.log"
    exit 1
  fi
  sleep 1
done
if ! curl -fsS http://127.0.0.1:8765/ >/dev/null 2>&1; then
  echo "GUI did not become ready. See $LOG_DIR/gui.log"
  exit 1
fi

if [[ "${MIP_NO_OPEN:-0}" != "1" ]]; then
  open http://127.0.0.1:8765
fi

echo
echo "GUI is ready: http://127.0.0.1:8765"
echo "Sign in with the token in $SECRETS_FILE"
echo "Press Ctrl-C here to stop the GUI and worker."

while kill -0 "$SERVER_PID" 2>/dev/null && kill -0 "$WORKER_PID" 2>/dev/null; do
  sleep 1
done

echo "A process stopped unexpectedly. Logs are in $LOG_DIR"
exit 1
