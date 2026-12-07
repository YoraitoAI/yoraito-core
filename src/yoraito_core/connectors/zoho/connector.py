"""Zoho Books as a :class:`~yoraito_core.connectors.base.Connector`.

What it pulls, and from where (all documented endpoints, read-only scopes):

* settings: ``GET /organizations/{id}`` and ``GET /settings/currencies``;
* master data: chart of accounts, contacts, items, the organisation;
* general ledger: ``GET /chartofaccounts/accounttransactions`` per account. A
  full sync reads every account's whole history, so balance-sheet balances are
  complete; that is one call per account per 200 postings;
* trial balance, P&L by month and balance sheet by month: computed from the
  stored ledger (see :mod:`.reports`), because Zoho's API has no report endpoints;
* AR and AP aging, summary and detail: from open invoices and bills.

Zoho's API has no budgets endpoint and no change list for the ledger
(``accounttransactions`` cannot filter by modified time), so ``changed_months``
returns ``None`` and the sync loop re-pulls recent months. Only the accrual
basis is available.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime

from ...ledger import to_table
from ...storage import SnapshotStore
from ..base import CompanySettings
from ..quickbooks.pull import report_key
from .client import ZohoClient, ZohoError
from .documents import pull_documents
from .reports import (
    aging_detail_cells,
    aging_summary_cells,
    balance_sheet_cells,
    ledger_rows,
    month_end,
    month_starts,
    open_items,
    profit_and_loss_cells,
    trial_balance_rows,
)

MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
INVOICE_STATUSES = ("sent", "viewed", "overdue", "partially_paid", "unpaid")
BILL_STATUSES = ("open", "overdue", "partially_paid")


def tenant_id_for(organization_id: str) -> str:
    return f"zoho-{organization_id}"


def fiscal_start_month(value) -> int:
    """Zoho's ``fiscal_year_start_month``: a month name when writing, a
    0-based number in responses (January is 0). Returns 1-12."""
    if isinstance(value, str) and value.strip().lower() in MONTHS:
        return MONTHS.index(value.strip().lower()) + 1
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 1
    return number + 1 if 0 <= number <= 11 else 12 if number == 12 else 1


def _check_basis(basis: str) -> None:
    if basis != "Accrual":
        raise ValueError("Zoho Books' account transactions are on the accrual basis; cash basis is not available")


class ZohoConnector:
    provider = "zoho"

    def __init__(self, client: ZohoClient) -> None:
        self.client = client
        self.account_id = client.organization_id
        self._settings: CompanySettings | None = None
        self._org: dict | None = None
        self._accounts: dict[str, dict] | None = None
        self.notes: list[str] = []

    @property
    def tenant_id(self) -> str:
        return tenant_id_for(self.account_id)

    # -- settings and master data -------------------------------------------------------

    def organization(self) -> dict:
        if self._org is None:
            self._org = self.client.get(f"organizations/{self.account_id}").get("organization") or {}
        return self._org

    def company_settings(self) -> CompanySettings:
        if self._settings is None:
            org = self.organization()
            currencies = self.client.all("settings/currencies", "currencies")
            self._settings = CompanySettings(
                name=org.get("name") or self.account_id,
                home_currency=org.get("currency_code") or "",
                multicurrency=len(currencies) > 1,
                class_tracking=False,
                location_tracking=False,
                fiscal_year_start_month=fiscal_start_month(org.get("fiscal_year_start_month")),
            )
        return self._settings

    def accounts(self) -> dict[str, dict]:
        if self._accounts is None:
            records = self.client.all("chartofaccounts", "chartofaccounts", {"filter_by": "AccountType.All"})
            self._accounts = {str(a["account_id"]): a for a in records if a.get("account_id")}
        return self._accounts

    def _master_row(self, entity: str, record: dict, entity_id: str, name: str | None, code: str | None,
                    active: bool | None, parent: str | None = None) -> dict:
        return {
            "tenant_id": self.tenant_id, "source_system": "zoho", "entity_type": entity, "entity_id": entity_id,
            "name": name, "fully_qualified_name": None, "code": code or None, "active": active,
            "parent_id": parent or None, "updated_at": None, "record_json": json.dumps(record, sort_keys=True),
            "source_ref": f"zoho:{entity}/{entity_id}",
        }

    def pull_master_data(self, store: SnapshotStore) -> dict:
        def active(record: dict) -> bool | None:
            if "is_active" in record:
                return bool(record["is_active"])
            status = record.get("status")
            return None if status is None else status == "active"

        lists = {
            "Account": [self._master_row("Account", a, str(a["account_id"]), a.get("account_name"),
                                         a.get("account_code"), active(a), a.get("parent_account_id"))
                        for a in self.accounts().values()],
            "Contact": [self._master_row("Contact", c, str(c.get("contact_id") or ""), c.get("contact_name"), None,
                                         active(c)) for c in self.client.paged("contacts", "contacts")],
            "Item": [self._master_row("Item", i, str(i.get("item_id") or ""), i.get("name"), i.get("sku"), active(i))
                     for i in self.client.paged("items", "items")],
            "Organization": [self._master_row("Organization", self.organization(), self.account_id,
                                              self.organization().get("name"), None, True)],
        }
        for entity, path, key, id_field, name_field, code_field in (
            ("Currency", "settings/currencies", "currencies", "currency_id", "currency_code", "currency_symbol"),
            ("Tax", "settings/taxes", "taxes", "tax_id", "tax_name", "tax_percentage"),
            ("Project", "projects", "projects", "project_id", "project_name", None),
        ):
            try:
                records = list(self.client.paged(path, key))
            except ZohoError as exc:
                if exc.status in (400, 403, 404):
                    continue
                raise
            lists[entity] = [self._master_row(entity, r, str(r.get(id_field) or ""), r.get(name_field),
                                              str(r.get(code_field)) if r.get(code_field) is not None else None, True)
                             for r in records]
        return {entity: store.write(self.tenant_id, "master_data", to_table("master_data", rows),
                                    {"entity": entity}, partition=entity)
                for entity, rows in lists.items()}

    # -- general ledger, trial balance and reports ----------------------------------------------

    def pull_general_ledger(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                            full_history: bool = False) -> dict:
        """Ledger months ``start``..``end``. With ``full_history``, every posting up
        to ``end`` is read and earlier months are written too."""
        _check_basis(basis)
        settings = self.company_settings()
        params = {"date_end": end.isoformat()}
        if not full_history:
            params["date_start"] = start.replace(day=1).isoformat()
        by_month: dict[str, list[dict]] = defaultdict(list)
        for account_id, account in self.accounts().items():
            postings = self.client.paged("chartofaccounts/accounttransactions", "transactions",
                                         {"account_id": account_id, **params})
            for row in ledger_rows(postings, account, self.tenant_id, settings.name, settings.home_currency):
                by_month[f"{row['transaction_date']:%Y-%m}"].append(row)
        months = {f"{m:%Y-%m}" for m in month_starts(start, end)}
        if full_history:
            months |= set(by_month)
        results = {}
        for month in sorted(months):
            first = date(int(month[:4]), int(month[5:7]), 1)
            partition = f"{basis}.{month}"
            results[partition] = store.write(
                self.tenant_id, "general_ledger", to_table("general_ledger", by_month.get(month, [])),
                {"start_date": first.isoformat(), "end_date": month_end(first).isoformat(),
                 "accounting_method": basis}, partition=partition)
        return results

    def _postings(self, store: SnapshotStore) -> list[tuple[str, date, object]]:
        if not store.current(self.tenant_id, "general_ledger"):
            return []
        table = store.sql(self.tenant_id, "SELECT account_id, transaction_date, debit - credit AS net "
                                          "FROM general_ledger WHERE source_system = 'zoho'")
        return [(r["account_id"], r["transaction_date"], r["net"]) for r in table.to_pylist()]

    def pull_trial_balance(self, store: SnapshotStore, as_of: date, basis: str = "Accrual") -> tuple:
        """Computed from the stored ledger, so pull the ledger first."""
        _check_basis(basis)
        settings = self.company_settings()
        rows = trial_balance_rows(self._postings(store), self.accounts(), self.tenant_id, as_of,
                                  settings.fiscal_year_start_month, settings.home_currency)
        return store.write(self.tenant_id, "trial_balance", to_table("trial_balance", rows),
                           {"as_of": as_of.isoformat(), "accounting_method": basis,
                            "computed_from": "general_ledger"})

    def pull_reports(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                     today: date | None = None) -> dict:
        """P&L and balance sheet by month (from the stored ledger), AR and AP aging as of ``today``."""
        _check_basis(basis)
        settings = self.company_settings()
        accounts = self.accounts()
        postings = self._postings(store)
        params = {"start_date": start.isoformat(), "end_date": end.isoformat(), "summarize_column_by": "Month",
                  "accounting_method": basis}
        results = {}
        key = report_key("ProfitAndLoss", **params)
        results["ProfitAndLoss"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", profit_and_loss_cells(postings, accounts, self.tenant_id, key, start, end,
                                                           basis, settings.home_currency)),
            {"report": "ProfitAndLoss", **params}, partition=key)
        key = report_key("BalanceSheet", **params)
        results["BalanceSheet"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", balance_sheet_cells(postings, accounts, self.tenant_id, key, start, end,
                                                         settings.fiscal_year_start_month, basis,
                                                         settings.home_currency)),
            {"report": "BalanceSheet", **params}, partition=key)

        as_of = today or date.today()
        invoices = open_items((i for s in INVOICE_STATUSES for i in self.client.paged("invoices", "invoices",
                                                                                     {"status": s})),
                              "invoice_id", as_of)
        bills = open_items((b for s in BILL_STATUSES for b in self.client.paged("bills", "bills", {"status": s})),
                           "bill_id", as_of)
        plan = (
            ("AgedReceivables", aging_summary_cells, (invoices, "customer_id", "customer_name")),
            ("AgedReceivableDetail", aging_detail_cells, (invoices, "Invoice", "invoice_number", "customer_name")),
            ("AgedPayables", aging_summary_cells, (bills, "vendor_id", "vendor_name")),
            ("AgedPayableDetail", aging_detail_cells, (bills, "Bill", "bill_number", "vendor_name")),
        )
        for name, build, args in plan:
            key = report_key(name, report_date=as_of.isoformat())
            rows = build(*args, self.tenant_id, name, key, as_of, settings.home_currency)
            results[name] = store.write(self.tenant_id, "report_cells", to_table("report_cells", rows),
                                        {"report": name, "report_date": as_of.isoformat()}, partition=key)
        return results

    # -- the Connector interface --------------------------------------------------------

    def _budget_note(self) -> None:
        note = "Zoho Books' API has no budgets endpoint; budgets were not pulled"
        if note not in self.notes:
            self.notes.append(note)

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        settings = self.company_settings()
        today = min(end, date.today())
        master = self.pull_master_data(store)
        ledger = self.pull_general_ledger(store, start, end, basis, full_history=True)
        self._budget_note()
        return {
            "settings": settings,
            "master_data": master,
            "documents": pull_documents(self.client, store, start, end),
            "general_ledger": ledger,
            "reports": self.pull_reports(store, start, end, basis, today),
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str] | None:
        """Zoho cannot list ledger changes since a time; the sync loop re-pulls recent months."""
        return None

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        months = sorted(set(months))
        ledger = {}
        documents = {}
        if months:
            first = date(int(months[0][:4]), int(months[0][5:7]), 1)
            last = month_end(date(int(months[-1][:4]), int(months[-1][5:7]), 1))
            ledger = self.pull_general_ledger(store, first, min(last, end), basis)
            documents = pull_documents(self.client, store, first, min(last, end))
        self._budget_note()
        return {
            "settings": self.company_settings(),
            "master_data": self.pull_master_data(store),
            "documents": documents,
            "general_ledger": ledger,
            "reports": self.pull_reports(store, history_start, end, basis, today),
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }
