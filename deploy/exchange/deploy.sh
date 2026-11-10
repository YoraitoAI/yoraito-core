#!/usr/bin/env bash
# Deploy the token exchange on a Linux host with Docker, nginx and certbot.
# Usage (from the repository root, as root or with sudo):
#   INTUIT_CLIENT_ID=... ./deploy/exchange/deploy.sh auth.example.com admin@example.com
# The client secret is read from INTUIT_CLIENT_SECRET or asked for, never taken
# as an argument (arguments end up in shell history and process lists).
set -euo pipefail

DOMAIN=${1:?usage: deploy.sh <domain> <certbot email>}
EMAIL=${2:?usage: deploy.sh <domain> <certbot email>}
HERE=$(cd "$(dirname "$0")" && pwd)

: "${INTUIT_CLIENT_ID:?set INTUIT_CLIENT_ID}"
if [ -z "${INTUIT_CLIENT_SECRET:-}" ]; then
    read -rsp "Intuit client secret: " INTUIT_CLIENT_SECRET
    echo
fi

umask 077
cat > "$HERE/.env" <<ENV
INTUIT_CLIENT_ID=$INTUIT_CLIENT_ID
INTUIT_CLIENT_SECRET=$INTUIT_CLIENT_SECRET
EXCHANGE_PUBLIC_URL=https://$DOMAIN
ENV

docker compose -f "$HERE/docker-compose.yml" up -d --build

sed "s/EXCHANGE_DOMAIN/$DOMAIN/g" "$HERE/nginx.conf" > /etc/nginx/sites-available/yoraito-exchange
ln -sf /etc/nginx/sites-available/yoraito-exchange /etc/nginx/sites-enabled/yoraito-exchange
nginx -t
systemctl reload nginx

# Gets the certificate and adds the HTTPS server block and redirect.
certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos -m "$EMAIL" --redirect

curl -fsS "https://$DOMAIN/health" >/dev/null && echo "Exchange is up at https://$DOMAIN"
echo "In the Intuit developer portal, add the redirect URI https://$DOMAIN/qbo/callback"
