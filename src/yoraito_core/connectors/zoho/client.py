"""Zoho Books API client.

Facts from Zoho's API reference (zoho.com/books/api/v3, checked 10 Nov 2026):

* Calls go to ``<api_domain>/books/v3/<path>?organization_id=<id>`` with
  ``Authorization: Zoho-oauthtoken <access token>``; ``api_domain`` comes
  from the token response and depends on the user's data centre.
* Responses carry ``code`` (0 is success) and ``message``; list endpoints page
  with ``page``/``per_page`` (200 at most) and say ``page_context.has_more_page``.
* Limits: 100 requests a minute per organisation; 5 concurrent calls on the
  Free plan, 10 on paid plans; 1,000 calls a day on Free, 2,000 Standard,
  5,000 Professional, 10,000 Premium and up.

The client keeps under the minute limit, refreshes the access token once on a
401, waits and retries on a 429 or a 5xx, and stops on a daily-limit answer so
a sync does not burn the rest of the organisation's allowance.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator

import httpx

from ...ratelimit import RateLimiter
from .auth import DEFAULT_API_DOMAIN, ZohoAuth, api_domain

PAGE_SIZE = 200


class ZohoError(Exception):
    def __init__(self, status: int, message: str, code: int | None = None) -> None:
        super().__init__(f"Zoho API {status}: {message}" + (f" (code {code})" if code is not None else ""))
        self.status = status
        self.code = code


class ZohoDailyLimit(ZohoError):
    """The organisation's daily call allowance is used up; try tomorrow."""


def _message(response: httpx.Response) -> tuple[str, int | None]:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200], None
    return str(body.get("message") or "")[:200], body.get("code")


class ZohoClient:
    def __init__(self, organization_id: str, auth_id: str, auth: ZohoAuth, http: httpx.Client,
                 domain: str = DEFAULT_API_DOMAIN, limiter: RateLimiter | None = None,
                 sleep: Callable[[float], None] = time.sleep, max_attempts: int = 4) -> None:
        self.organization_id = organization_id
        self.auth_id = auth_id
        self.auth = auth
        self.http = http
        self.base_url = f"{api_domain(domain)}/books/v3"
        # 100 a minute per organisation; 5 at a time on the Free plan.
        self.limiter = limiter or RateLimiter(per_minute=90, per_second=5)
        self.sleep = sleep
        self.max_attempts = max_attempts

    def get(self, path: str, params: dict | None = None) -> dict:
        refreshed = False
        query = {**(params or {}), "organization_id": self.organization_id}
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.acquire(self.organization_id)
            response = self.http.get(
                f"{self.base_url}/{path}", params=query, timeout=120.0,
                headers={"Authorization": f"Zoho-oauthtoken {self.auth.access_token(self.auth_id)}",
                         "Accept": "application/json"},
            )
            if response.status_code == 401 and not refreshed:
                self.auth.invalidate_access(self.auth_id)
                refreshed = True
                continue
            if response.status_code == 429:
                message, code = _message(response)
                if "day" in message.lower():
                    raise ZohoDailyLimit(429, message or "daily API limit reached", code)
                if attempt < self.max_attempts:
                    self.sleep(float(response.headers.get("Retry-After") or 60))
                    continue
            if response.status_code >= 500 and attempt < self.max_attempts:
                self.sleep(min(2 ** attempt, 30))
                continue
            if response.status_code != 200:
                message, code = _message(response)
                raise ZohoError(response.status_code, message, code)
            body = response.json()
            if body.get("code", 0) != 0:
                raise ZohoError(200, str(body.get("message") or "")[:200], body.get("code"))
            return body
        raise ZohoError(0, "gave up after retries")

    def paged(self, path: str, key: str, params: dict | None = None) -> Iterator[dict]:
        """Every record of a list endpoint, page by page."""
        page = 1
        while True:
            body = self.get(path, {**(params or {}), "page": page, "per_page": PAGE_SIZE})
            records = body.get(key) or []
            yield from records
            if not records or not (body.get("page_context") or {}).get("has_more_page"):
                return
            page += 1

    def all(self, path: str, key: str, params: dict | None = None) -> list[dict]:
        return list(self.paged(path, key, params))
