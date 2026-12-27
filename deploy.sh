#!/usr/bin/env bash
# One-shot deployment on a fresh Ubuntu/Debian VPS.
# Usage:  DOMAIN=example.com ./deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

DOMAIN="${DOMAIN:-localhost}"

if ! command -v docker >/dev/null 2>&1; then
  echo "Installing Docker..."
  curl -fsSL https://get.docker.com | sh
fi

# Firewall: SSH + HTTP/HTTPS only (skipped silently if ufw is absent).
if command -v ufw >/dev/null 2>&1; then
  ufw allow OpenSSH >/dev/null 2>&1 || true
  ufw allow 80/tcp >/dev/null 2>&1 || true
  ufw allow 443/tcp >/dev/null 2>&1 || true
  ufw --force enable >/dev/null 2>&1 || true
fi

cat > .env <<EOF
DOMAIN=${DOMAIN}
MAX_FILE_MB=2048
MAX_CONCURRENT_JOBS=3
RATE_LIMIT_PER_MINUTE=20
JOB_TTL_MINUTES=30
EOF

docker compose up -d --build
echo
echo "Waiting for the app to become healthy..."
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8080/api/health >/dev/null 2>&1; then
    echo "OK: app is running."
    if [ "$DOMAIN" = "localhost" ]; then
      echo "Local test:  http://localhost:8080"
      echo "For public HTTPS, point your domain DNS A record to this server,"
      echo "then re-run:  DOMAIN=your-domain.com ./deploy.sh"
    else
      echo "Your site:   https://${DOMAIN}"
      echo "(HTTPS certificate is issued automatically by Caddy once DNS points here.)"
    fi
    exit 0
  fi
  sleep 2
done
echo "App did not become healthy in time. Check logs: docker compose logs -f"
exit 1
