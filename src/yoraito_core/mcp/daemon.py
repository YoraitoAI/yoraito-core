"""Calls from an MCP server to its tool's daemon on 127.0.0.1.

The MCP server runs as the same OS user as the daemon, so it can read the
per-install key from the keychain and send it like any other local client.
Errors come back as messages an AI client can act on: the daemon is not
running, a company is unknown, the request was refused.
"""

from __future__ import annotations

import httpx

from ..installkey import KEY_HEADER


class DaemonError(Exception):
    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(f"{code} (HTTP {status})" + (f": {detail}" if detail and detail != code else ""))
        self.status = status
        self.code = code


class DaemonNotRunning(DaemonError):
    pass


class DaemonClient:
    def __init__(self, base_url: str, install_key: str, http: httpx.Client | None = None,
                 start_hint: str = "Start it with its `serve` command.", timeout: float = 120.0) -> None:
        if not base_url.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("the daemon must be on 127.0.0.1")
        self.base_url = base_url.rstrip("/")
        self.start_hint = start_hint
        self.http = http or httpx.Client(timeout=timeout)
        self.headers = {KEY_HEADER: install_key, "Accept": "application/json"}

    def request(self, method: str, path: str, *, params: dict | None = None, json: dict | None = None):
        url = path if path.startswith("http") else f"{self.base_url}{path}"
        try:
            response = self.http.request(method, url, params=params, json=json, headers=self.headers)
        except httpx.ConnectError:
            raise DaemonNotRunning(0, "daemon_not_running", f"nothing is listening on {self.base_url}. "
                                   f"{self.start_hint}") from None
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            code = str(body.get("error") or body.get("detail") or "request_failed")
            raise DaemonError(response.status_code, code, str(body.get("message", "")))
        return response.json()

    def get(self, path: str, **params):
        return self.request("GET", path, params={k: v for k, v in params.items() if v is not None})

    def post(self, path: str, body: dict | None = None):
        return self.request("POST", path, json=body or {})

    def put(self, path: str, body: dict | None = None):
        return self.request("PUT", path, json=body or {})
