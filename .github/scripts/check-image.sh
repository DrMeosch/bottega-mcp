#!/usr/bin/env bash
# Start a runtime image against the disposable database of the workflow (the network bottega-mcp-ci) and wait until
# its own health check passes: check-image.sh IMAGE [PLATFORM]
set -euo pipefail

image=$1
platform=${2:-}
name=bottega-mcp-check

docker rm -f "$name" > /dev/null 2>&1 || true
# An emulated platform needs minutes for its first start, so its health check gets a longer start period.
docker run -d --name "$name" --network bottega-mcp-ci ${platform:+--platform "$platform" --pull always} \
  --health-start-period 300s --health-timeout 60s \
  -e BOTTEGA_MCP_GATEWAY_URL=http://127.0.0.1:9/v1 \
  -e BOTTEGA_MCP_DEFAULT_MODEL=check \
  -e BOTTEGA_MCP_OPENWEBUI_URL=http://127.0.0.1:9 \
  -e BOTTEGA_MCP_DATABASE_URL=postgresql://media:test-only-password@bottega-mcp-db:5432/media \
  "$image"

status=starting
for _ in $(seq 150); do
  status=$(docker inspect --format '{{.State.Health.Status}}' "$name")
  running=$(docker inspect --format '{{.State.Running}}' "$name")
  if [ "$status" = healthy ] || [ "$running" != true ]; then
    break
  fi
  sleep 2
done
docker logs "$name"
test "$status" = healthy
test "$(docker inspect --format '{{.Config.User}}' "$name")" = app
# Stopped, not killed, so that the next server finds the database free.
docker stop -t 60 "$name" > /dev/null
docker rm "$name" > /dev/null
echo "healthy: $image ${platform}"
