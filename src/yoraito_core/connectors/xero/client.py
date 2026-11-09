"""Xero Accounting API client.

Limits from Xero's docs (checked 9 Nov 2026), per connected organisation:
60 calls a minute, 5 at a time, and 1,000 calls a day on the free Starter app
tier (5,000 on paid tiers); 10,000 a minute per app. A 429 carries
``Retry-After`` and ``X-Rate-Limit-Problem``; every response carries
``X-DayLimit-Remaining``. The client keeps under the minute limit, waits on a
429, and stops before the daily allowance runs out so a sync never leaves the
organisation unable to call Xero for the rest of the day.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from datetime import date, datetime, timezone

import httpx

from ...ratelimit import RateLimiter
from .auth import XeroAuth

API = "https://api.xero.com/api.xro/2.0"
PAGE_SIZE = 1000
DAY_RESERVE = 50  # calls left for the user's other Xero apps and our next sync
_DOTNET_DATE = re.compile(r"/Date\((-?\d+)([+-]\d{4})?\)/")


class XeroError(Exception):
    def __init__(self, status: int, message: str, problem: str = "") -> None:
        super().__init__(f"Xero API {status}: {message}" + (f" ({problem})" if problem else ""))
        self.status = status
        self.problem = problem


class XeroDailyLimit(XeroError):
    """The organisation's daily call allowance is nearly used up; try tomorrow."""


class XeroNotPermitted(XeroError):
    """The app may not use this endpoint (e.g. Journals below the Advanced tier)."""


def parse_xero_date(value: str | None) -> date | None:
    """Xero dates come as ``/Date(1475625600000+0000)/`` or ISO text."""
    if not value:
        return None
    match = _DOTNET_DATE.search(value)
    if match:
        return datetime.fromtimestamp(int(match.group(1)) / 1000, tz=timezone.utc).date()
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


class XeroClient:
    def __init__(self, tenant_id: str, auth_id: str, auth: XeroAuth, http: httpx.Client,
                 limiter: RateLimiter | None = None, sleep: Callable[[float], None] = time.sleep,
                 max_attempts: int = 4) -> None:
        self.tenant_id = tenant_id
        self.auth_id = auth_id
        self.auth = auth
        self.http = http
        # 60 a minute and 5 in flight per organisation; one thread per company keeps the second.
        self.limiter = limiter or RateLimiter(per_minute=55, per_second=5)
        self.sleep = sleep
        self.max_attempts = max_attempts
        self.day_remaining: int | None = None

    def get(self, path: str, params: dict | None = None, headers: dict | None = None) -> dict:
        if self.day_remaining is not None and self.day_remaining <= DAY_RESERVE:
            raise XeroDailyLimit(429, f"only {self.day_remaining} Xero calls left today for this organisation")
        refreshed = False
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.acquire(self.tenant_id)
            response = self.http.get(
                f"{API}/{path}",
                params=params,
                headers={"Authorization": f"Bearer {self.auth.access_token(self.auth_id)}",
                         "xero-tenant-id": self.tenant_id, "Accept": "application/json", **(headers or {})},
                timeout=120.0,
            )
            remaining = response.headers.get("X-DayLimit-Remaining")
            if remaining and remaining.isdigit():
                self.day_remaining = int(remaining)
            if response.status_code == 401 and not refreshed:
                self.auth.invalidate_access(self.auth_id)
                refreshed = True
                continue
            if response.status_code == 429:
                problem = response.headers.get("X-Rate-Limit-Problem", "")
                if problem.lower() == "day":
                    raise XeroDailyLimit(429, "Xero's daily call limit for this organisation is used up", problem)
                if attempt < self.max_attempts:
                    self.sleep(float(response.headers.get("Retry-After", 60)))
                    continue
            if response.status_code >= 500 and attempt < self.max_attempts:
                self.sleep(min(2 ** attempt, 30))
                continue
            if response.status_code == 403 or (response.status_code == 401 and refreshed):
                # A second 401 right after a fresh token means the app may not use this endpoint.
                raise XeroNotPermitted(response.status_code, _message(response))
            if response.status_code != 200:
                raise XeroError(response.status_code, _message(response),
                                response.headers.get("X-Rate-Limit-Problem", ""))
            return response.json()
        raise XeroError(0, "gave up after retries")

    def paged(self, path: str, key: str, params: dict | None = None) -> Iterator[dict]:
        """Every record of a paged endpoint (Contacts, Invoices, BankTransactions, ...).

        Stops on an empty page, not a short one: an endpoint that ignores
        ``pageSize`` returns 100 a page, and a short-page check would stop early.
        """
        page = 1
        while True:
            body = self.get(path, {**(params or {}), "page": page, "pageSize": PAGE_SIZE})
            records = body.get(key) or []
            if not records:
                return
            yield from records
            page += 1

    def all(self, path: str, key: str, params: dict | None = None) -> list[dict]:
        """An endpoint that returns everything in one response (Accounts, TrackingCategories, ...)."""
        return self.get(path, params).get(key) or []

    def report(self, name: str, **params: str) -> dict:
        body = self.get(f"Reports/{name}", {k: v for k, v in params.items() if v is not None})
        reports = body.get("Reports") or []
        if not reports:
            raise XeroError(200, f"Xero returned no {name} report")
        return reports[0]

    def journals(self, offset: int = 0, payments_only: bool = False) -> Iterator[dict]:
        """Every journal after ``offset`` (a JournalNumber), oldest first, 100 per call.

        Xero recommends offset over If-Modified-Since and warns that a partial
        page does not prove the end, so this stops only on an empty page.
        ``payments_only`` gives cash-basis journals.
        """
        while True:
            params = {"offset": offset, "paymentsOnly": "true"} if payments_only else {"offset": offset}
            batch = self.get("Journals", params).get("Journals") or []
            if not batch:
                return
            yield from batch
            offset = max(j.get("JournalNumber", offset) for j in batch)


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase
    if isinstance(body, dict):
        return body.get("Message") or body.get("Detail") or body.get("Title") or response.reason_phrase
    return response.reason_phrase
