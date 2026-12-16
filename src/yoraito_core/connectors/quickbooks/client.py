"""QuickBooks Online Accounting API client.

Limits this follows (Intuit "API call limits and throttles" and "Change data
capture", checked 6 Nov 2026):

* 500 requests a minute and 10 a second per company and app; HTTP 429 means
  wait 60 seconds. :class:`~yoraito_core.ratelimit.RateLimiter` keeps headroom.
* A query returns at most 1,000 entities, so every pull pages with
  ``STARTPOSITION``/``MAXRESULTS``.
* Requests time out after 120 seconds on Intuit's side.
* CDC covers the last 30 days and returns at most 1,000 objects. It has no
  end date, so a truncated entity cannot be paged; that entity gets a full
  re-pull instead, which also catches deletions.
* CDC does not cover JournalCode, TaxAgency, TimeActivity, TaxCode, TaxRate.
* Minor versions below 75 are answered as 75 since 1 Aug 2025; this client
  pins 75 explicitly as Intuit recommends.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from ...ratelimit import RateLimiter
from ..writes import Expense, JournalEntry, WriteResult, expense_payload, journal_payload
from .auth import TokenVault

BASE_URLS = {
    "production": "https://quickbooks.api.intuit.com",
    "sandbox": "https://sandbox-quickbooks.api.intuit.com",
}
MINOR_VERSION = "75"
PAGE_SIZE = 1000
CDC_WINDOW = timedelta(days=30)
CDC_MAX_OBJECTS = 1000
CDC_UNSUPPORTED = {"JournalCode", "TaxAgency", "TimeActivity", "TaxCode", "TaxRate"}
REPORTS = {
    "TrialBalance",
    "ProfitAndLoss",
    "ProfitAndLossDetail",
    "BalanceSheet",
    "GeneralLedger",
    "CashFlow",
    "AgedReceivables",
    "AgedReceivableDetail",
    "AgedPayables",
    "AgedPayableDetail",
}
_ENTITY = re.compile(r"^[A-Za-z]{2,40}$")


class QboError(Exception):
    def __init__(self, status: int, message: str, intuit_tid: str = "") -> None:
        super().__init__(f"QuickBooks API {status}: {message} (intuit_tid={intuit_tid})")
        self.status = status
        self.intuit_tid = intuit_tid


class CdcWindowExpired(Exception):
    """The last sync is older than CDC's 30 days: do a full pull."""


@dataclass
class CdcResult:
    changed: dict[str, list[dict]] = field(default_factory=dict)
    deleted: dict[str, list[str]] = field(default_factory=dict)
    truncated: set[str] = field(default_factory=set)
    server_time: str = ""


def _fault_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.reason_phrase
    fault = body.get("Fault") or body.get("fault") or {}
    errors = fault.get("Error") or fault.get("error") or []
    if errors:
        first = errors[0]
        return f"{first.get('code', '')} {first.get('Message') or first.get('message', '')}: {first.get('Detail') or first.get('detail', '')}".strip()
    return response.reason_phrase


class QboClient:
    def __init__(
        self,
        realm_id: str,
        vault: TokenVault,
        http: httpx.Client,
        environment: str = "production",
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 4,
    ) -> None:
        if not realm_id.isdigit():
            raise ValueError("realm id must be numeric")
        self.realm_id = realm_id
        self.vault = vault
        self.http = http
        self.base = f"{BASE_URLS[environment]}/v3/company/{realm_id}"
        self.limiter = limiter or RateLimiter()
        self.sleep = sleep
        self.max_attempts = max_attempts

    # -- transport -----------------------------------------------------------------

    def get(self, path: str, params: dict | None = None) -> dict:
        params = {**(params or {}), "minorversion": MINOR_VERSION}
        refreshed = False
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.acquire(self.realm_id)
            response = self.http.get(
                f"{self.base}/{path}",
                params=params,
                headers={
                    "Authorization": f"Bearer {self.vault.access_token(self.realm_id)}",
                    "Accept": "application/json",
                },
                timeout=130.0,
            )
            if response.status_code == 401 and not refreshed:
                # Revoked or expired early: refresh once, then give up.
                self.vault.invalidate_access(self.realm_id)
                refreshed = True
                continue
            if response.status_code == 429 and attempt < self.max_attempts:
                self.sleep(float(response.headers.get("Retry-After", 60)))
                continue
            if response.status_code >= 500 and attempt < self.max_attempts:
                self.sleep(min(2 ** attempt, 30))
                continue
            if response.status_code != 200:
                raise QboError(response.status_code, _fault_message(response), response.headers.get("intuit_tid", ""))
            return response.json()
        raise QboError(0, "gave up after retries", "")

    # -- entities ------------------------------------------------------------------

    def _write(self, method: str, path: str, body: dict, idempotency_key: str | None = None) -> dict:
        refreshed = False
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.acquire(self.realm_id)
            response = self.http.request(
                method, f"{self.base}/{path}", params={"minorversion": MINOR_VERSION}, json=body,
                headers={"Authorization": f"Bearer {self.vault.access_token(self.realm_id)}",
                         "Accept": "application/json", "Content-Type": "application/json",
                         **({"Request-Id": idempotency_key} if idempotency_key else {})},
                timeout=130.0,
            )
            if response.status_code == 401 and not refreshed:
                self.vault.invalidate_access(self.realm_id)
                refreshed = True
                continue
            if response.status_code == 429 and attempt < self.max_attempts:
                self.sleep(float(response.headers.get("Retry-After", 60)))
                continue
            if response.status_code >= 500 and attempt < self.max_attempts:
                self.sleep(min(2 ** attempt, 30))
                continue
            if response.status_code not in (200, 201):
                raise QboError(response.status_code, _fault_message(response), response.headers.get("intuit_tid", ""))
            return response.json() if response.content else {}
        raise QboError(0, "gave up after retries", "")

    def post(self, path: str, body: dict, idempotency_key: str | None = None) -> dict:
        return self._write("POST", path, body, idempotency_key)

    def put(self, path: str, body: dict) -> dict:
        return self._write("PUT", path, body)

    def delete(self, path: str) -> dict:
        return self._write("DELETE", path, {})

    def create_journal_entry(self, entry: JournalEntry, dry_run: bool = False,
                             idempotency_key: str | None = None) -> WriteResult:
        body = journal_payload("quickbooks", entry)
        if dry_run:
            return WriteResult("quickbooks", "journal_entry", True, raw=body, dry_run=True)
        raw = self.post("journalentry", body, idempotency_key=idempotency_key)
        entity = raw.get("JournalEntry") or {}
        return WriteResult("quickbooks", "journal_entry", True, str(entity.get("Id") or "") or None, raw=raw)

    def create_expense(self, expense: Expense, dry_run: bool = False,
                       idempotency_key: str | None = None) -> WriteResult:
        body = expense_payload("quickbooks", expense)
        if dry_run:
            return WriteResult("quickbooks", "expense", True, raw=body, dry_run=True)
        raw = self.post("purchase", body, idempotency_key=idempotency_key)
        entity = raw.get("Purchase") or {}
        return WriteResult("quickbooks", "expense", True, str(entity.get("Id") or "") or None, raw=raw)

    def query_all(self, entity: str, where: str | None = None) -> Iterator[dict]:
        """Every record of ``entity``, 1,000 at a time.

        ``where`` is passed through to Intuit's query language, so callers must
        only build it from trusted values (dates, ids), never from user text.
        """
        if not _ENTITY.match(entity):
            raise ValueError(f"invalid entity: {entity!r}")
        position = 1
        while True:
            sql = f"SELECT * FROM {entity}"  # nosec B608 - entity matches _ENTITY; where is built by callers from dates and ids only
            if where:
                sql += f" WHERE {where}"
            sql += f" STARTPOSITION {position} MAXRESULTS {PAGE_SIZE}"
            page = self.get("query", {"query": sql}).get("QueryResponse", {}).get(entity, [])
            yield from page
            if len(page) < PAGE_SIZE:
                return
            position += PAGE_SIZE

    def count(self, entity: str) -> int:
        if not _ENTITY.match(entity):
            raise ValueError(f"invalid entity: {entity!r}")
        return int(self.get("query", {"query": f"SELECT COUNT(*) FROM {entity}"})  # nosec B608 - entity matches _ENTITY above
                   .get("QueryResponse", {}).get("totalCount", 0))

    def company_info(self) -> dict:
        return self.get(f"companyinfo/{self.realm_id}").get("CompanyInfo", {})

    def preferences(self) -> dict:
        """Includes ``CurrencyPrefs.MultiCurrencyEnabled`` and the home currency."""
        return self.get("preferences").get("Preferences", {})

    # -- change data capture -------------------------------------------------------

    def cdc(self, entities: list[str], changed_since: datetime, now: datetime | None = None) -> CdcResult:
        now = now or datetime.now(timezone.utc)
        if changed_since.tzinfo is None:
            raise ValueError("changed_since must be timezone-aware")
        if now - changed_since >= CDC_WINDOW:
            raise CdcWindowExpired(changed_since.isoformat())
        unsupported = set(entities) & CDC_UNSUPPORTED
        if unsupported:
            raise ValueError(f"CDC does not cover {sorted(unsupported)}; use query_all")
        for entity in entities:
            if not _ENTITY.match(entity):
                raise ValueError(f"invalid entity: {entity!r}")
        body = self.get("cdc", {"entities": ",".join(entities), "changedSince": changed_since.isoformat()})
        result = CdcResult(server_time=body.get("time", ""))
        for block in body.get("CDCResponse", []):
            for response in block.get("QueryResponse", []):
                for name, objects in response.items():
                    if not isinstance(objects, list):
                        continue
                    live = [o for o in objects if o.get("status") != "Deleted"]
                    gone = [o["Id"] for o in objects if o.get("status") == "Deleted"]
                    result.changed.setdefault(name, []).extend(live)
                    result.deleted.setdefault(name, []).extend(gone)
                    if len(objects) >= CDC_MAX_OBJECTS:
                        result.truncated.add(name)
        return result

    # -- reports -------------------------------------------------------------------

    def report(self, name: str, **params: str) -> dict:
        if name not in REPORTS:
            raise ValueError(f"unknown report: {name}")
        return self.get(f"reports/{name}", {k: v for k, v in params.items() if v is not None})
