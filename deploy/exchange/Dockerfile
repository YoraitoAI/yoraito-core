# Hosted token exchange (yoraito_core.exchange) for Yoraito's own Intuit app.
# Build from the repository root:
#   docker build -f deploy/exchange/Dockerfile -t yoraito-exchange .
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[exchange]"

USER nobody
EXPOSE 8000
# Access logs stay off: the callback's query string carries the authorization code.
CMD ["uvicorn", "--factory", "yoraito_core.exchange.app:create_app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", "*"]
