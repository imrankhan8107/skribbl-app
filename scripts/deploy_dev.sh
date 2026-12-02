#!/bin/bash
set -euo pipefail

DEV_DIR="${DEV_DIR:-/home/ubuntu/skribbl-app-dev}"
BRANCH="${1:-${GIT_BRANCH:-dev}}"
DEV_DOMAIN="${DEV_DOMAIN:-dev-skribbl-app.duckdns.org}"
REPO_URL="https://github.com/imrankhan8107/skribbl-app.git"

echo "=== Deploying Dev Environment ($BRANCH -> $DEV_DOMAIN) at $(date) ==="

if [ ! -d "$DEV_DIR/.git" ]; then
  git clone "$REPO_URL" "$DEV_DIR"
fi

git config --global --add safe.directory "$DEV_DIR" || true
cd "$DEV_DIR"
git fetch origin "$BRANCH" --quiet
git checkout -B "$BRANCH" "origin/$BRANCH"
git reset --hard "origin/$BRANCH"

docker build -t skribbl-app-dev .

TURN_ENV_FLAG=""
if [ -f "/etc/skribbl-turn.env" ]; then
  TURN_ENV_FLAG="--env-file /etc/skribbl-turn.env"
fi

docker stop skribbl-dev >/dev/null 2>&1 || true
docker rm skribbl-dev >/dev/null 2>&1 || true

# Run dev container on port 8001 (isolated from prod on 8000)
# shellcheck disable=SC2086
docker run -d \
  --name skribbl-dev \
  --restart always \
  -p 127.0.0.1:8001:8000 \
  $TURN_ENV_FLAG \
  -e PORT=8000 \
  skribbl-app-dev

# Configure Nginx reverse proxy for dev-skribbl-app.duckdns.org if not yet set up
if systemctl is-active --quiet nginx; then
  if [ ! -f "/etc/nginx/sites-available/skribbl-dev" ]; then
    cat <<EOF > /etc/nginx/sites-available/skribbl-dev
server {
    listen 80;
    server_name ${DEV_DOMAIN};

    client_max_body_size 10M;

    location / {
        proxy_pass http://127.0.0.1:8001;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$connection_upgrade;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
    }
}
EOF
    ln -sf /etc/nginx/sites-available/skribbl-dev /etc/nginx/sites-enabled/skribbl-dev
    nginx -t && systemctl reload nginx
  fi

  if [ ! -d "/etc/letsencrypt/live/${DEV_DOMAIN}" ]; then
    certbot --nginx -d "${DEV_DOMAIN}" --non-interactive --agree-tos --register-unsafely-without-email --redirect || {
      echo "Warning: Certbot SSL for ${DEV_DOMAIN} failed (check DuckDNS DNS). HTTP remains active."
    }
  fi
fi

for i in $(seq 1 15); do
  if curl -fsS http://127.0.0.1:8001/health >/dev/null 2>&1; then
    echo "=== Dev Deployment healthy at https://${DEV_DOMAIN} ($(date)) ==="
    docker image prune -f >/dev/null 2>&1 || true
    exit 0
  fi
  sleep 2
done

echo "Warning: Dev /health check did not respond within 30s"
docker logs --tail 30 skribbl-dev || true
exit 1
