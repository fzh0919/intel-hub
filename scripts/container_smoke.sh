#!/usr/bin/env bash
# Start an image with throwaway settings and wait until it reports itself healthy.
set -euo pipefail

image="${1:?usage: container_smoke.sh <image>}"
work="$(mktemp -d)"
name="intel-hub-smoke-$$"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$work"' EXIT

cat > "$work/env" <<'ENV'
LLM_API_KEY=sk-smoke-0123456789abcdef
LLM_BASE_URL=https://llm.invalid/v1
LLM_MODEL=smoke
TELEGRAM_BOT_TOKEN=123456:smoke_token_not_real_000000000
TELEGRAM_CHAT_ID=1
INTEL_INGEST_TOKEN=smoke-ingest-0123456789abcdef0123456789
INTEL_READ_TOKEN=smoke-read-0123456789abcdef0123456789ab
ENV
echo "sources: []" > "$work/config.yaml"
chmod 755 "$work"
chmod 644 "$work/config.yaml"

docker run -d --name "$name" --env-file "$work/env" \
  -v "$work/config.yaml:/app/config.yaml:ro" "$image" python -m src.main --no-bot >/dev/null

for _ in $(seq 1 30); do
  if docker exec "$name" python -m src.healthcheck; then
    docker exec "$name" python -m src.backup_cli create
    docker stop -t 20 "$name" >/dev/null
    code="$(docker inspect -f '{{.State.ExitCode}}' "$name")"
    echo "healthy; stopped with exit code $code"
    [ "$code" = 0 ] && exit 0
    break
  fi
  sleep 1
done
docker logs "$name"
exit 1
