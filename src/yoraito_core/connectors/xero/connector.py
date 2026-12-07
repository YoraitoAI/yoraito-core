"""Xero as a :class:`~yoraito_core.connectors.base.Connector`.

What comes from where:

* settings: ``Organisation`` (name, base currency, financial year end),
  ``Currencies`` (more than one means multicurrency), ``TrackingCategories``;
* master data: Accounts, Contacts, Items, TrackingCategories, Currencies,
  Organisation (archived records included);
* budgets: every budget, 24 months a request;
* reports: P&L by month, balance sheet at each month end, trial balance, and
  AR and AP aging computed from open invoices (Xero's API ages one contact at
  a time). Xero's API has no cash flow statement;
* general ledger: the ``Journals`` endpoint. Xero allows it only for apps on
  the Advanced tier and above, after a security assessment. Without it the
  ledger is skipped (and said so in the result) while everything else syncs.

Incremental sync uses journal numbers: journals are never edited (a change
posts new ones), so everything after the highest stored number is new.

P&L months: Xero compares up to 11 earlier periods, applying the same day
range to each, so a range ending in a 31-day month covers whole months. The
connector asks for 12 months at a time ending in a 31-day month, and for a
single month when the newest month has fewer days, then merges the columns.
"""

from __future__ import annotations

import json
from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timedelta

from ...ledger import to_table
from ...storage import SnapshotStore
from ..base import BASES, CompanySettings, FullSyncRequired
from ..quickbooks.pull import report_key
from .client import XeroClient, XeroNotPermitted, parse_xero_date
from .documents import pull_documents
from .reports import aging_cells, aging_detail_cells, journal_rows, report_cell_rows, trial_balance_rows

MASTER_ENDPOINTS = [  # (entity, path, response key, paged, params)
    ("Account", "Accounts", "Accounts", False, {}),
    ("Contact", "Contacts", "Contacts", True, {"includeArchived": "true", "summaryOnly": "true"}),
    ("Item", "Items", "Items", False, {}),
    ("TrackingCategory", "TrackingCategories", "TrackingCategories", False, {"includeArchived": "true"}),
    ("Currency", "Currencies", "Currencies", False, {}),
]
# Documents whose id a journal names as SourceID, for the contact on each ledger line.
CONTACT_SOURCES = [("Invoices", "Invoices", "InvoiceID"), ("CreditNotes", "CreditNotes", "CreditNoteID"),
                   ("BankTransactions", "BankTransactions", "BankTransactionID"), ("Payments", "Payments", "PaymentID")]


def _months(start: date, end: date) -> list[date]:
    out, cursor = [], start.replace(day=1)
    while cursor <= end:
        out.append(cursor)
        cursor = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
    return out


def _add_months(first: date, n: int) -> date:
    m = first.month - 1 + n
    return date(first.year + m // 12, m % 12 + 1, 1)


def _month_end(first: date) -> date:
    return first.replace(day=monthrange(first.year, first.month)[1])


def pnl_requests(months: list[date]) -> list[tuple[date, date, int]]:
    """``(fromDate, toDate, periods)`` requests covering ``months`` exactly."""
    remaining = sorted(months)
    plan = []
    while remaining:
        last = remaining[-1]
        if monthrange(last.year, last.month)[1] == 31:
            take = min(12, len(remaining))
            plan.append((last, _month_end(last), take - 1))
            remaining = remaining[:-take]
        else:
            plan.append((last, _month_end(last), 0))
            remaining = remaining[:-1]
    return plan


class XeroConnector:
    provider = "xero"

    def __init__(self, client: XeroClient) -> None:
        self.client = client
        self.account_id = client.tenant_id
        self._settings: CompanySettings | None = None
        self._org: dict | None = None
        self._tracking: list[str] = []
        self._new_journals: list[dict] | None = None
        self._since: datetime | None = None
        self.notes: list[str] = []

    @property
    def tenant_id(self) -> str:
        return f"xero-{self.account_id}"

    # -- settings and master data -------------------------------------------------------

    def organisation(self) -> dict:
        if self._org is None:
            orgs = self.client.all("Organisation", "Organisations")
            self._org = orgs[0] if orgs else {}
        return self._org

    def company_settings(self) -> CompanySettings:
        if self._settings is None:
            org = self.organisation()
            currencies = self.client.all("Currencies", "Currencies")
            categories = [c for c in self.client.all("TrackingCategories", "TrackingCategories")
                          if c.get("Status", "ACTIVE") == "ACTIVE"]
            self._tracking = [c["TrackingCategoryID"] for c in categories[:2]]
            end_month = int(org.get("FinancialYearEndMonth") or 12)
            self._settings = CompanySettings(
                name=org.get("LegalName") or org.get("Name") or self.account_id,
                home_currency=org.get("BaseCurrency") or "",
                multicurrency=len(currencies) > 1,
                class_tracking=len(categories) > 0,
                location_tracking=len(categories) > 1,
                fiscal_year_start_month=end_month % 12 + 1,
            )
        return self._settings

    def pull_master_data(self, store: SnapshotStore) -> dict:
        results = {}
        for entity, path, key, paged, params in MASTER_ENDPOINTS:
            records = list(self.client.paged(path, key, params)) if paged else self.client.all(path, key, params)
            results[entity] = store.write(self.tenant_id, "master_data",
                                          to_table("master_data", [self._master_row(entity, r) for r in records]),
                                          {"entity": entity}, partition=entity)
        org_row = self._master_row("Organisation", self.organisation())
        results["Organisation"] = store.write(self.tenant_id, "master_data", to_table("master_data", [org_row]),
                                              {"entity": "Organisation"}, partition="Organisation")
        return results

    def _master_row(self, entity: str, record: dict) -> dict:
        ids = {"Account": "AccountID", "Contact": "ContactID", "Item": "ItemID", "TrackingCategory": "TrackingCategoryID",
               "Currency": "Code", "Organisation": "OrganisationID"}
        entity_id = str(record.get(ids[entity]) or "")
        status = record.get("Status") or record.get("ContactStatus")
        return {
            "tenant_id": self.tenant_id, "source_system": "xero", "entity_type": entity, "entity_id": entity_id,
            "name": record.get("Name") or record.get("Description"), "fully_qualified_name": None,
            "code": record.get("Code") if entity != "Currency" else None,
            "active": None if status is None else status == "ACTIVE",
            "parent_id": None, "updated_at": None,
            "record_json": json.dumps(record, sort_keys=True), "source_ref": f"xero:{entity}/{entity_id}",
        }

    def _accounts(self, store: SnapshotStore) -> dict[str, dict]:
        try:
            _, table = store.read(self.tenant_id, "master_data", partition="Account")
        except KeyError:
            return {a["AccountID"]: a for a in self.client.all("Accounts", "Accounts")}
        return {r["entity_id"]: json.loads(r["record_json"]) for r in table.to_pylist()}

    # -- budgets ------------------------------------------------------------------------

    def pull_budgets(self, store: SnapshotStore, start: date, end: date) -> tuple:
        rows = []
        for summary in self.client.all("Budgets", "Budgets"):
            budget_id = summary["BudgetID"]
            chunk = start.replace(day=1)
            while chunk <= end:
                stop = min(end, _month_end(_add_months(chunk, 23)))  # Xero returns 24 months at most
                detail = self.client.get(f"Budgets/{budget_id}", {"DateFrom": chunk.isoformat(),
                                                                  "DateTo": stop.isoformat()})
                budget = detail.get("Budgets") or {}
                budget = budget[0] if isinstance(budget, list) else budget
                tracking = budget.get("Tracking") or []
                for line in budget.get("BudgetLines") or []:
                    for i, balance in enumerate(line.get("BudgetBalances") or line.get("Balances") or []):
                        period = balance.get("Period") or ""
                        if len(period) < 7:
                            continue
                        rows.append({
                            "tenant_id": self.tenant_id, "source_system": "xero", "budget_id": budget_id,
                            "budget_name": budget.get("Description") or summary.get("Description"),
                            "budget_type": budget.get("Type") or summary.get("Type"), "entry_type": "Monthly",
                            "active": True, "period_date": date(int(period[:4]), int(period[5:7]), 1),
                            "account_id": line.get("AccountID") or "", "account_name": line.get("AccountCode"),
                            "class_id": (tracking[0].get("TrackingOptionID") if tracking else None),
                            "location_id": None, "customer_id": None,
                            "amount": _decimal(balance.get("Amount") if balance.get("Amount") is not None
                                               else balance.get("UnitAmount")),
                            "source_ref": f"xero:Budgets/{budget_id}#{line.get('AccountID')}/{period}",
                        })
                chunk = _add_months(chunk, 24)
        return store.write(self.tenant_id, "budget", to_table("budget", rows), {"start": start.isoformat(),
                                                                                 "end": end.isoformat()})

    # -- reports ------------------------------------------------------------------------

    def pull_reports(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                     today: date | None = None) -> dict:
        if basis not in BASES:
            raise ValueError("accounting_method must be Accrual or Cash")
        settings = self.company_settings()
        cash = "true" if basis == "Cash" else None
        months = _months(start, end)
        results = {}

        pnl = [self.client.report("ProfitAndLoss", fromDate=f.isoformat(), toDate=t.isoformat(),
                                  periods=str(p) if p else None, timeframe="MONTH" if p else None,
                                  standardLayout="true", paymentsOnly=cash)
               for f, t, p in pnl_requests(months)]
        params = {"start_date": start.isoformat(), "end_date": end.isoformat(), "summarize_column_by": "Month",
                  "accounting_method": basis}
        key = report_key("ProfitAndLoss", **params)
        results["ProfitAndLoss"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", report_cell_rows(pnl, self.tenant_id, "ProfitAndLoss", key, basis,
                                                      settings.home_currency)),
            {"report": "ProfitAndLoss", **params}, partition=key)

        balance = []
        for i in range(0, len(months), 12):  # 11 earlier periods per request at most
            chunk = months[i:i + 12]
            balance.append(self.client.report("BalanceSheet", date=_month_end(chunk[-1]).isoformat(),
                                              periods=str(len(chunk) - 1) if len(chunk) > 1 else None,
                                              timeframe="MONTH" if len(chunk) > 1 else None,
                                              standardLayout="true", paymentsOnly=cash))
        key = report_key("BalanceSheet", **params)
        results["BalanceSheet"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", report_cell_rows(balance, self.tenant_id, "BalanceSheet", key, basis,
                                                      settings.home_currency)),
            {"report": "BalanceSheet", **params}, partition=key)

        as_of = today or date.today()
        for name, detail_name, kind in (("AgedReceivables", "AgedReceivableDetail", "ACCREC"),
                                        ("AgedPayables", "AgedPayableDetail", "ACCPAY")):
            invoices = list(self.client.paged("Invoices", "Invoices", {
                "where": f'Type=="{kind}" AND Status=="AUTHORISED"'}))
            key = report_key(name, report_date=as_of.isoformat())
            results[name] = store.write(
                self.tenant_id, "report_cells",
                to_table("report_cells", aging_cells(invoices, self.tenant_id, name, key, as_of,
                                                     settings.home_currency)),
                {"report": name, "report_date": as_of.isoformat()}, partition=key)
            detail_key = report_key(detail_name, report_date=as_of.isoformat())
            results[detail_name] = store.write(
                self.tenant_id, "report_cells",
                to_table("report_cells", aging_detail_cells(invoices, kind, self.tenant_id, detail_name,
                                                             detail_key, as_of, settings.home_currency)),
                {"report": detail_name, "report_date": as_of.isoformat()}, partition=detail_key)
        return results

    def pull_trial_balance(self, store: SnapshotStore, as_of: date, basis: str = "Accrual") -> tuple:
        settings = self.company_settings()
        report = self.client.report("TrialBalance", date=as_of.isoformat(),
                                    paymentsOnly="true" if basis == "Cash" else None)
        rows = trial_balance_rows(report, self.tenant_id, self._accounts(store), as_of, settings.home_currency)
        return store.write(self.tenant_id, "trial_balance", to_table("trial_balance", rows),
                           {"as_of": as_of.isoformat(), "accounting_method": basis})

    # -- general ledger -----------------------------------------------------------------

    def _contacts(self, since: datetime | None = None) -> dict[str, tuple[str, str, str]]:
        headers_since = {"If-Modified-Since": since.strftime("%Y-%m-%dT%H:%M:%S")} if since else None
        found: dict[str, tuple[str, str, str]] = {}
        for path, key, id_field in CONTACT_SOURCES:
            page = 1
            while True:
                body = self.client.get(path, {"page": page, "pageSize": 1000}, headers=headers_since)
                records = body.get(key) or []
                if not records:
                    break
                for record in records:
                    contact = record.get("Contact") or (record.get("Invoice") or {}).get("Contact") or {}
                    if contact.get("ContactID"):
                        kind = "Customer" if record.get("Type") in ("ACCREC", "ACCRECCREDIT", "RECEIVE") else "Vendor"
                        found[record.get(id_field, "")] = (kind, contact["ContactID"], contact.get("Name", ""))
                page += 1
        return found

    def _journals(self, offset: int, basis: str) -> list[dict]:
        return list(self.client.journals(offset, payments_only=basis == "Cash"))

    def _write_months(self, store: SnapshotStore, journals: list[dict], months: Iterable[str], basis: str,
                      contacts: dict, keep_stored: bool) -> dict:
        settings = self.company_settings()
        accounts = self._accounts(store)
        rows = journal_rows(journals, self.tenant_id, settings.name, settings.home_currency, accounts,
                            self._tracking, contacts)
        by_month: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            by_month[f"{row['transaction_date']:%Y-%m}"].append(row)
        results = {}
        for month in sorted(set(months)):
            partition = f"{basis}.{month}"
            month_rows = by_month.get(month, [])
            if keep_stored:
                try:
                    _, stored = store.read(self.tenant_id, "general_ledger", partition=partition)
                    known = {r["line_item_id"] for r in month_rows}
                    month_rows = [r for r in stored.to_pylist() if r["line_item_id"] not in known] + month_rows
                except KeyError:
                    pass
            results[partition] = store.write(self.tenant_id, "general_ledger", to_table("general_ledger", month_rows),
                                             {"month": month, "accounting_method": basis}, partition=partition)
        return results

    def pull_general_ledger(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        try:
            journals = self._journals(0, basis)
        except XeroNotPermitted:
            self.notes.append("Xero did not allow the Journals endpoint (Advanced tier and above); "
                              "the general ledger was not pulled")
            return {}
        months = [f"{m:%Y-%m}" for m in _months(start, end)]
        return self._write_months(store, journals, months, basis, self._contacts(), keep_stored=False)

    # -- the Connector interface --------------------------------------------------------

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        settings = self.company_settings()
        return {
            "settings": settings,
            "master_data": self.pull_master_data(store),
            "budget": self.pull_budgets(store, start, end),
            "documents": pull_documents(self.client, store, start, end),
            "general_ledger": self.pull_general_ledger(store, start, end, basis),
            "reports": self.pull_reports(store, start, end, basis),
            "trial_balance": self.pull_trial_balance(store, end if end <= date.today() else date.today(), basis),
            "notes": list(self.notes),
        }

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str] | None:
        """Months of journals numbered after the highest one stored."""
        if not store.current(self.tenant_id, "general_ledger"):
            return None  # no ledger (Journals not allowed, or not pulled yet): recent months only
        top = store.sql(self.tenant_id, """
            SELECT max(CAST(regexp_extract(source_ref, 'Journals/([0-9]+)', 1) AS BIGINT)) AS n
            FROM general_ledger WHERE source_system = 'xero'""").column("n").to_pylist()[0]
        if top is None:
            raise FullSyncRequired("no Xero journal numbers stored")
        self._since = since
        try:
            self._new_journals = list(self.client.journals(int(top)))
        except XeroNotPermitted:
            return None
        return {f"{parse_xero_date(j.get('JournalDate')):%Y-%m}" for j in self._new_journals
                if parse_xero_date(j.get("JournalDate"))}

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        months = sorted(set(months))
        ledger = {}
        if self._new_journals is not None and store.current(self.tenant_id, "general_ledger"):
            # Journals are never edited, so a month is what is stored plus the new journals in it.
            # Documents a new journal points at were changed when it was posted.
            contacts = self._contacts(self._since - timedelta(days=1) if self._since else None)
            ledger = self._write_months(store, self._new_journals, months, basis, contacts, keep_stored=True)
        first = date(int(months[0][:4]), int(months[0][5:7]), 1) if months else end
        if months:
            year, month = int(months[-1][:4]), int(months[-1][5:7])
            last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        else:
            last = end
        return {
            "settings": self.company_settings(),
            "master_data": self.pull_master_data(store),
            "budget": self.pull_budgets(store, history_start, end),
            "documents": pull_documents(self.client, store, first, min(last, end)),
            "general_ledger": ledger,
            # The whole history window: templates read the latest run of each report.
            "reports": self.pull_reports(store, history_start, end, basis, today),
            "trial_balance": self.pull_trial_balance(store, today, basis),
        }


def _decimal(value):
    from ...money import parse_json_amount

    return parse_json_amount(value if value is not None else 0)
