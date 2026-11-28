#!/bin/sh
# Deploy VYBE to the docker host (.3) and wire Caddy on (.8).
#
# Usage: ./deploy.sh [user@host] [caddy-host]
#   ./deploy.sh rock@192.168.1.3 rock@192.168.1.8
#
# Idempotent: safe to re-run after code changes.
set -e

APP=vybe
PORT=8099
DOCKER_HOST=${1:-rock@192.168.1.3}
CADDY_HOST=${2:-rock@192.168.1.8}
DOMAIN=${DOMAIN:-vybe.neurogrid.space}
REMOTE_DIR=/home/rock/vybe

echo "==> syncing source to $DOCKER_HOST:$REMOTE_DIR"
ssh "$DOCKER_HOST" "mkdir -p $REMOTE_DIR"
rsync -az --delete \
  --exclude '.git' --exclude 'config' --exclude '.test-*' --exclude '__pycache__' \
  ./ "$DOCKER_HOST:$REMOTE_DIR/"

echo "==> building and starting container"
ssh "$DOCKER_HOST" "cd $REMOTE_DIR && docker compose up -d --build"

echo "==> waiting for health"
i=0
while [ $i -lt 30 ]; do
  if ssh "$DOCKER_HOST" "curl -fsS http://localhost:$PORT/api/health" >/dev/null 2>&1; then
    echo "    healthy"
    break
  fi
  i=$((i+1))
  sleep 2
done
[ $i -lt 30 ] || { echo "!! health check failed"; exit 1; }

echo "==> ensuring Caddy has $DOMAIN"
ssh "$CADDY_HOST" "grep -q '$DOMAIN' /etc/caddy/Caddyfile || \
  printf '\n%s {\n\tencode zstd gzip\n\treverse_proxy 192.168.1.3:%s {\n\t\tflush_interval -1\n\t}\n}\n' '$DOMAIN' '$PORT' >> /etc/caddy/Caddyfile"

echo "==> validating + reloading Caddy"
ssh "$CADDY_HOST" "caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 && \
  (systemctl reload caddy 2>/dev/null || docker restart caddy 2>/dev/null || true)"

echo "==> done"
echo "    local : http://192.168.1.3:$PORT"
echo "    public: https://$DOMAIN"
