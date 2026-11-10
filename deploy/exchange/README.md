# Hosted token exchange

`yoraito_core.exchange` lets a desktop install use Yoraito's own Intuit app
without shipping the Intuit client secret: the exchange holds the secret, swaps
the login code for tokens, seals them to the daemon's public key and sends the
browser back to the daemon on 127.0.0.1. It stores nothing and never calls the
QuickBooks data API. See the module docstring for the endpoints.

## Deploy

On a Linux host with Docker, nginx and certbot, and a DNS name pointing at it:

```bash
INTUIT_CLIENT_ID=... ./deploy/exchange/deploy.sh auth.example.com admin@example.com
```

The script asks for the Intuit client secret (or reads `INTUIT_CLIENT_SECRET`),
writes `deploy/exchange/.env` with mode 600, builds and starts the container on
127.0.0.1:8000, puts nginx in front and gets a certificate with certbot.

Then:

1. In the Intuit developer portal, add the redirect URI `https://<domain>/qbo/callback`.
2. In yoraito-sync, set `qbo_hosted_exchange_url` to `https://<domain>` and
   `qbo_hosted_client_id` to the Intuit client id.

## Notes

- Access logs are off in both uvicorn and nginx, because the callback's query
  string carries the authorization code.
- `GET /health` answers `{"ok": true}` for monitoring.
- To rotate the client secret, run the script again with the new one.
