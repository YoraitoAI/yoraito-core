"""A fake Business Central that answers in the shapes API v2.0 documents, for tests and demos.

It serves the Entra token endpoint and, per company, ``companyInformation``, ``accounts``, ``accountingPeriods`` and
``generalLedgerEntries`` (with the ``$filter`` forms the connector sends: ``postingDate ge/le`` and
``lastModifiedDateTime gt``, joined by ``and``), paged with ``@odata.nextLink``. Plug it into the connector with
``httpx.Client(transport=fake.transport())``.

:meth:`FakeBusinessCentral.add_company_from_rows` builds a company from a general-ledger export (one row per entry:
posting date, document number, account number, description and a signed amount, as Navision's "General Ledger
Entries" export has them), so a demo can run against a client's own exported books before it has a Business
Central login. It never calls Microsoft.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import httpx

TOKEN_HOST = "login.microsoftonline.com"  # nosec B105
API_HOST = "api.businesscentral.dynamics.com"
_COMPANY = re.compile(r"/companies\(([^)]+)\)/(\w+)$")
_CLAUSE = re.compile(r"(\w+)\s+(ge|le|gt|lt|eq)\s+(\S+)")


def default_category(number: str) -> str:
    """A demo default for charts numbered by section (1 assets ... 5 cost of sales, rest expenses)."""
    first = str(number).strip()[:1]
    return {"1": "Assets", "2": "Liabilities", "3": "Equity", "4": "Income", "5": "CostOfGoodsSold"}.get(first, "Expense")


class FakeBusinessCentral:
    def __init__(self, tenant: str = "contoso.onmicrosoft.com", environment: str = "production",
                 client_id: str = "fake-client", client_secret: str = "fake-secret", page_size: int = 500) -> None:  # nosec B107
        self.tenant = tenant
        self.environment = environment
        self.client_id = client_id
        self.client_secret = client_secret
        self.page_size = page_size
        self.companies: dict[str, dict] = {}
        self.requests: list[str] = []

    # -- building companies -------------------------------------------------------------------

    def add_company(self, name: str, *, currency: str = "USD", fiscal_year_start: str = "2026-01-01",
                    accounts: list[dict] | None = None, entries: list[dict] | None = None,
                    periods: list[dict] | None = None, company_id: str | None = None) -> str:
        company_id = company_id or str(uuid.uuid5(uuid.NAMESPACE_URL, f"bc-fake:{name}"))
        self.companies[company_id] = {
            "company": {"id": company_id, "name": name, "displayName": name, "businessProfileId": "",
                        "systemVersion": "25.0"},
            "info": {"id": company_id, "displayName": name, "currencyCode": currency,
                     "currentFiscalYearStartDate": fiscal_year_start, "lastModifiedDateTime": "2026-01-01T00:00:00Z"},
            "accounts": list(accounts or []), "entries": list(entries or []), "periods": list(periods or []),
        }
        return company_id

    def add_company_from_rows(self, name: str, rows: list[dict], *, account_names: dict[str, str] | None = None,
                              category=default_category, currency: str = "USD",
                              fiscal_year_start: str = "2026-01-01") -> str:
        """``rows``: dicts with ``posting_date``, ``document_number``, ``account_number``, ``description`` and
        ``amount`` (debit positive) or ``debit``/``credit``."""
        names = account_names or {}
        numbers = sorted({str(r["account_number"]).strip() for r in rows if str(r.get("account_number") or "").strip()})
        accounts = [{"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"bc-fake:{name}:{n}")), "number": n,
                     "displayName": names.get(n) or f"Account {n}", "category": category(n), "subCategory": "",
                     "blocked": False, "accountType": "Posting", "directPosting": True,
                     "lastModifiedDateTime": "2026-01-01T00:00:00Z"} for n in numbers]
        ids = {a["number"]: a["id"] for a in accounts}
        entries = []
        for i, r in enumerate(sorted(rows, key=lambda r: str(r["posting_date"])), start=1):
            number = str(r.get("account_number") or "").strip()
            if not number:
                continue
            if "amount" in r and r["amount"] is not None:
                amount = Decimal(str(r["amount"]))
                debit, credit = (amount, Decimal(0)) if amount >= 0 else (Decimal(0), -amount)
            else:
                debit, credit = Decimal(str(r.get("debit") or 0)), Decimal(str(r.get("credit") or 0))
            day = r["posting_date"]
            day = day.isoformat()[:10] if isinstance(day, date) else str(day)[:10]
            entries.append({"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"bc-fake:{name}:entry:{i}")), "entryNumber": i,
                            "postingDate": day, "documentNumber": str(r.get("document_number") or ""),
                            "documentType": str(r.get("document_type") or " "), "accountId": ids[number],
                            "accountNumber": number, "description": str(r.get("description") or ""),
                            "debitAmount": float(debit), "creditAmount": float(credit),
                            "additionalCurrencyDebitAmount": 0, "additionalCurrencyCreditAmount": 0,
                            "lastModifiedDateTime": f"{day}T12:00:00Z"})
        return self.add_company(name, currency=currency, fiscal_year_start=fiscal_year_start, accounts=accounts,
                                entries=entries)

    # -- serving -------------------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        if request.url.host == TOKEN_HOST:
            form = parse_qs(request.content.decode())
            if form.get("client_id") != [self.client_id] or form.get("client_secret") != [self.client_secret]:
                return httpx.Response(401, json={"error": "invalid_client",
                                                 "error_description": "AADSTS7000215: Invalid client secret provided."})
            return httpx.Response(200, json={"token_type": "Bearer", "expires_in": 3599, "access_token": "fake-token"})  # nosec B105
        if request.url.host != API_HOST:
            return httpx.Response(404, json={"error": {"code": "NotFound", "message": "unknown host"}})
        if request.headers.get("Authorization") != "Bearer fake-token":
            return httpx.Response(401, json={"error": {"code": "Unauthorized", "message": "token missing"}})
        path = urlparse(str(request.url)).path
        prefix = f"/v2.0/{self.tenant}/{self.environment}/api/v2.0"
        if not path.startswith(prefix):
            return httpx.Response(404, json={"error": {"code": "BadRequest_ResourceNotFound",
                                                       "message": "environment not found"}})
        rest = path[len(prefix):]
        if rest == "/companies":
            return self._page(request, [c["company"] for c in self.companies.values()])
        match = _COMPANY.search(rest)
        if not match or match.group(1) not in self.companies:
            return httpx.Response(404, json={"error": {"code": "BadRequest_ResourceNotFound",
                                                       "message": "company not found"}})
        company, resource = self.companies[match.group(1)], match.group(2)
        if resource == "companyInformation":
            return httpx.Response(200, json={"value": [company["info"]]})
        source = {"accounts": company["accounts"], "accountingPeriods": company["periods"],
                  "generalLedgerEntries": company["entries"]}.get(resource)
        if source is None:
            return httpx.Response(404, json={"error": {"code": "BadRequest_NotFound",
                                                       "message": f"resource {resource} not served by the fake"}})
        return self._page(request, self._filter(source, request.url.params.get("$filter")))

    @staticmethod
    def _filter(records: list[dict], expression: str | None) -> list[dict]:
        if not expression:
            return records
        out = records
        for field, op, value in _CLAUSE.findall(expression):
            value = value.strip("'")
            test = {"ge": lambda a, b: a >= b, "le": lambda a, b: a <= b, "gt": lambda a, b: a > b,
                    "lt": lambda a, b: a < b, "eq": lambda a, b: a == b}[op]
            out = [r for r in out if r.get(field) is not None and test(str(r[field]), value)]
        return out

    def _page(self, request: httpx.Request, records: list[dict]) -> httpx.Response:
        skip = int(request.url.params.get("$skiptoken") or 0)
        page = records[skip: skip + self.page_size]
        body: dict = {"@odata.context": "fake", "value": page}
        if skip + self.page_size < len(records):
            body["@odata.nextLink"] = str(request.url.copy_merge_params({"$skiptoken": str(skip + self.page_size)}))
        return httpx.Response(200, content=json.dumps(body, default=str), headers={"Content-Type": "application/json"})


# Column names a ledger export may use for each field (Navision / Business Central "General Ledger Entries", or plain).
EXPORT_COLUMNS = {
    "posting_date": ("Posting Date", "posting_date", "postingDate", "Date"),
    "document_number": ("Document No.", "document_number", "documentNumber", "Document No"),
    "document_type": ("Document Type", "document_type", "documentType"),
    "account_number": ("G/L Account No.", "account_number", "accountNumber", "Account No."),
    "account_name": ("G/L Account Name", "account_name", "Account Name"),
    "description": ("Description", "description"),
    "amount": ("Amount", "amount"),
    "debit": ("Debit Amount", "debit"),
    "credit": ("Credit Amount", "credit"),
}


def rows_from_export(path: str) -> tuple[list[dict], dict[str, str]]:
    """Ledger rows (and account names, when the export has them) from a CSV or .xlsx ledger export."""
    import csv
    from pathlib import Path

    file = Path(path)
    if file.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook  # the files extra

        sheet = load_workbook(file, read_only=True, data_only=True).worksheets[0]
        values = list(sheet.iter_rows(values_only=True))
        header, body = [str(h or "").strip() for h in values[0]], values[1:]
        records = [dict(zip(header, r)) for r in body]
    else:
        with file.open(newline="", encoding="utf-8-sig") as handle:
            records = list(csv.DictReader(handle))
    if not records:
        return [], {}
    present = set(records[0])
    pick = {field: next((c for c in names if c in present), None) for field, names in EXPORT_COLUMNS.items()}
    if not pick["posting_date"] or not pick["account_number"] or not (pick["amount"] or pick["debit"]):
        raise ValueError(f"{file.name}: needs a posting date, an account number and an amount (or debit/credit) column")
    rows, names = [], {}
    for record in records:
        if record.get(pick["posting_date"]) in (None, ""):
            continue
        row = {field: record.get(column) for field, column in pick.items() if column}
        number = str(row.get("account_number") or "").strip()
        if number.endswith(".0"):
            number = number[:-2]
        row["account_number"] = number
        if row.get("account_name"):
            names.setdefault(number, str(row["account_name"]))
        rows.append(row)
    return rows, names
