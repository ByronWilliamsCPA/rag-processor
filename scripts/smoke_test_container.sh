#!/usr/bin/env bash
# Run the built image the way production does: gateway + RQ worker + Redis.
# Uploads one file and waits for its job to reach a final state.
#
# Usage: scripts/smoke_test_container.sh <image>
# Building the image does not prove it starts, so CI runs this after the build.
set -euo pipefail

image="${1:?usage: $0 <image>}"
port="${SMOKE_PORT:-18000}"
redis_port="${SMOKE_REDIS_PORT:-16379}"
prefix="rag-smoke-$$"
volume="${prefix}-uploads"
base="http://127.0.0.1:${port}"

cleanup() {
  local code=$?
  if [ "$code" -ne 0 ]; then
    echo "::group::container logs"
    docker logs "${prefix}-app" 2>&1 | tail -40 || true
    docker logs "${prefix}-worker" 2>&1 | tail -40 || true
    echo "::endgroup::"
  fi
  docker rm --force --volumes "${prefix}-app" "${prefix}-worker" "${prefix}-redis" >/dev/null 2>&1 || true
  docker volume rm "$volume" >/dev/null 2>&1 || true
  exit "$code"
}
trap cleanup EXIT

fetch() { curl --silent --show-error --fail --noproxy '*' --max-time 10 "$@"; }
json() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

common=(
  --network host
  --volume "${volume}:/data/uploads"
  --env RAG_PROCESSOR_CLOUDFLARE_ENABLED=false
  --env RAG_PROCESSOR_ENQUEUE_ENABLED=true
  --env RAG_PROCESSOR_REDIS_HOST=127.0.0.1
  --env "RAG_PROCESSOR_REDIS_PORT=${redis_port}"
)

docker run -d --name "${prefix}-redis" --network host redis:7-alpine \
  redis-server --port "$redis_port" --bind 127.0.0.1 >/dev/null
docker run -d --name "${prefix}-app" "${common[@]}" "$image" \
  uvicorn rag_processor.main:app --host 127.0.0.1 --port "$port" >/dev/null
docker run -d --name "${prefix}-worker" "${common[@]}" "$image" \
  rq worker high default low --url "redis://127.0.0.1:${redis_port}/0" >/dev/null

echo "Waiting for the gateway"
for _ in $(seq 1 30); do
  fetch "${base}/health/live" >/dev/null 2>&1 && break
  sleep 1
done
fetch "${base}/health/live" >/dev/null

echo "Uploading a file"
batch_id="$(printf 'smoke test\n' \
  | fetch -F 'files=@-;filename=smoke.txt;type=text/plain' "${base}/api/v1/ingest" \
  | json "['batch_id']")"

echo "Waiting for batch ${batch_id} to finish"
status=queued
for _ in $(seq 1 30); do
  status="$(fetch "${base}/api/v1/batch/${batch_id}" | json "['status']")"
  case "$status" in
    completed | partial | failed)
      echo "Smoke test passed: the worker finished the batch with status '${status}'"
      exit 0
      ;;
  esac
  sleep 1
done
echo "::error::batch never left status '${status}'; the worker is not processing jobs"
exit 1
