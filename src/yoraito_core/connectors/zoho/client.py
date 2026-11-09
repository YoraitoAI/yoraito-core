"""Zoho Books API client.

Facts from Zoho's developer docs (checked 10 Nov 2026):

* Base URL: https://www.zohoapis.com/books/v3/ (US). Other regions:
  EU: https://www.zohoapis.eu/books/v3/
  India: https://www.zohoapis.in/books/v3/
  Australia: https://www.zohoapis.com.au/books/v3/
  China: https://www.zohoapis.com.cn/books/v3/
  Japan: https://www.zohoapis.jp/books/v3/
* Every request needs ``organization_id`` as a query parameter.
* OAuth 2.0: access tokens expire in 1 hour, refresh tokens are long-lived.
* Rate limits vary by plan (typically 100/min per organization).
* Pagination: ``page`` and ``per_page`` (max 200 per page).
* Responses are JSON with a ``code`` field (0 = success) and ``message``.
* Zoho does not have change data capture. Use ``last_modified_time`` for
  incremental sync where supported, otherwise full re-pull.
* Zoho does not have a GeneralLedger report endpoint. The GL is available
  via the ``/journals`` endpoint.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

from .auth import ZohoAuthError


class ZohoClient:
    """Thin wrapper around Zoho Books' REST API."""

    def __init__(self, access_token: str, organization_id: str,
                 api_domain: str = "https://www.zohoapis.com",
                 http: httpx.Client | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.access_token = access_token
        self.organization_id = organization_id
        self.api_domain = api_domain.rstrip("/")
        self.base_url = f"{self.api_domain}/books/v3"
        self.http = http or httpx.Client(timeout=120)
        self.clock = clock

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Zoho-oauthtoken {self.access_token}",
            "Accept": "application/json",
        }

    def _params(self, extra: dict | None = None) -> dict[str, str]:
        params = {"organization_id": self.organization_id}
        if extra:
            params.update(extra)
        return params

    def get(self, path: str, params: dict | None = None) -> dict:
        response = self.http.get(
            f"{self.base_url}/{path}",
            headers=self._headers(),
            params=self._params(params),
        )
        if response.status_code != 200:
            raise ZohoAuthError(f"Zoho API returned {response.status_code}: {response.text[:200]}")
        data = response.json()
        if data.get("code", 0) != 0:
            raise ZohoAuthError(f"Zoho API error: {data.get('message', 'unknown')}")
        return data

    def all(self, path: str, key: str, params: dict | None = None) -> list[dict]:
        """Fetch all pages of a list endpoint."""
        results = []
        page = 1
        while True:
            p = dict(params or {})
            p["page"] = str(page)
            p["per_page"] = "200"
            data = self.get(path, p)
            items = data.get(key, [])
            if not items:
                break
            results.extend(items)
            page_context = data.get("page_context", {})
            if not page_context.get("has_more_page", False):
                break
            page += 1
        return results

    def report(self, path: str, params: dict | None = None) -> dict:
        """Fetch a report endpoint."""
        return self.get(path, params)
