"""Sage Accounting as a :class:`~yoraito_core.connectors.base.Connector`.

What it pulls, and from where (API v3.1, read-only scope):

* settings: ``GET /businesses/{id}`` (name) and ``GET /financial_settings``
  (``year_end_date``, ``base_currency``, ``multi_currency_enabled``,
  ``accounting_type`` accrual or cash, ``accounts_start_date``);
* master data: ledger accounts and their types, contacts (customers and
  suppliers), products, services, the business record. Products and services
  are skipped with a note when the user's role or tier does not reach them;
* general ledger: ``GET /ledger_entries`` joined to ``GET /transactions`` (see
  :mod:`.reports`), by month into ``"{basis}.{YYYY-MM}"`` partitions. A full
  sync reads the whole history so balance-sheet balances are complete;
* trial balance, P&L by month and balance sheet by month: computed from the
  stored ledger. Where Sage's ``/trial_balance`` answers (UK, Ireland,
  Canada), it is stored too and any account where it and the ledger disagree
  is listed in the result's ``notes``;
* AR and AP aging, summary and detail, from open sales and purchase invoices.
  Not in it: unallocated credit notes (``/sales_credit_notes`` and
  ``/purchase_credit_notes`` carry an ``outstanding_amount`` and could be
  added), payments on account, and opening-balance invoices
  (``/contact_opening_balances`` has no outstanding amount or due date). So
  the totals can differ from Sage's own aged debtors and creditors.

Change tracking: ``/transactions`` and ``/ledger_entries`` take
``updated_or_created_since`` (inclusive), so :meth:`SageConnector.changed_months`
lists the months of every transaction or entry created or changed since the
last sync, plus the months the stored ledger still holds those transactions
in. The transactions guide says the list includes deleted transactions; it
does not say whether deleting one moves its ``updated_at``, which is what
makes a deletion show up here.

Facts are from Sage's v3.1 Swagger file and guides, as cited in
:mod:`.client` and :mod:`.reports` (checked 11 Nov 2026).

The ledger is on the business's own basis (``financial_settings.accounting_type``);
asking for the other basis is refused. Sage's API has no budgets.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone

from ...ledger import to_table
from ...storage import SnapshotStore
from ..base import CompanySettings, FullSyncRequired, ledger_months
from ..quickbooks.pull import report_key
from .client import SageClient, SageError, SageNotPermitted
from .documents import pull_documents
from .reports import (
    account_info,
    aging_detail_cells,
    aging_summary_cells,
    balance_sheet_cells,
    fiscal_start_month,
    ledger_rows,
    month_end,
    month_starts,
    open_items,
    parse_timestamp,
    profit_and_loss_cells,
    sage_trial_balance_cells,
    tie_out,
    trial_balance_rows,
)

# Attributes asked for on the big lists; the rest of each record is not needed.
ENTRY_ATTRIBUTES = "date,debit,credit,ledger_account,transaction,contact,deleted,description,created_at,updated_at"
TRANSACTION_ATTRIBUTES = "date,reference,transaction_type,deleted,contact,total,updated_at"
_INVOICE = ("contact,contact_name,reference,date,due_date,total_amount,outstanding_amount,"
            "base_currency_total_amount,base_currency_outstanding_amount,currency,status,deleted_at")
SALES_INVOICE_ATTRIBUTES = _INVOICE + ",invoice_number"
PURCHASE_INVOICE_ATTRIBUTES = _INVOICE + ",vendor_reference"
# Changes within this long before the last sync are read again, for clocks that disagree.
CHANGE_OVERLAP = timedelta(minutes=5)


def tenant_id_for(business_id: str) -> str:
    return f"sage-{business_id}"


def _first(month: str) -> date:
    return date(int(month[:4]), int(month[5:7]), 1)


def month_runs(months: Iterable[str]) -> list[tuple[date, date]]:
    """Consecutive ``YYYY-MM`` months grouped into ``(first day, last day)`` ranges."""
    runs: list[list[date]] = []
    for month in sorted(set(months)):
        first = _first(month)
        if runs and month_end(runs[-1][1]) + timedelta(days=1) == first:
            runs[-1][1] = first
        else:
            runs.append([first, first])
    return [(a, month_end(b)) for a, b in runs]


class SageConnector:
    provider = "sage"

    def __init__(self, client: SageClient, business_name: str | None = None) -> None:
        self.client = client
        self.account_id = client.business_id
        self._business_name = business_name
        self._business: dict | None = None
        self._financial: dict | None = None
        self._settings: CompanySettings | None = None
        self._accounts: dict[str, dict] | None = None
        self.notes: list[str] = []

    @property
    def tenant_id(self) -> str:
        return tenant_id_for(self.account_id)

    def _note(self, note: str) -> None:
        if note not in self.notes:
            self.notes.append(note)

    # -- settings ---------------------------------------------------------------------------

    def business(self) -> dict:
        if self._business is None:
            try:
                self._business = self.client.get(f"businesses/{self.account_id}")
            except SageError as exc:
                # The reference lists /businesses for fewer countries than the rest of the API.
                if exc.status not in (403, 404):
                    raise
                self._business = {"id": self.account_id, "name": self._business_name}
        return self._business

    def financial_settings(self) -> dict:
        if self._financial is None:
            self._financial = self.client.get("financial_settings")
        return self._financial

    def basis(self) -> str:
        return "Cash" if str(self.financial_settings().get("accounting_type") or "").lower() == "cash" else "Accrual"

    def year_end(self) -> date:
        value = self.financial_settings().get("year_end_date")
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            raise SageError(200, f"financial_settings has no usable year_end_date ({value!r})") from None

    def company_settings(self) -> CompanySettings:
        if self._settings is None:
            financial = self.financial_settings()
            business = self.business()
            self._settings = CompanySettings(
                name=business.get("name") or business.get("displayed_as") or self._business_name or self.account_id,
                home_currency=str((financial.get("base_currency") or {}).get("id") or ""),
                multicurrency=bool(financial.get("multi_currency_enabled")),
                class_tracking=False,
                location_tracking=False,
                fiscal_year_start_month=fiscal_start_month(self.year_end()),
            )
        return self._settings

    def _check_basis(self, basis: str) -> None:
        own = self.basis()
        if basis != own:
            raise ValueError(f"this Sage business keeps its books on the {own.lower()} basis "
                             f"(financial_settings.accounting_type); {basis} is not available")

    # -- master data ------------------------------------------------------------------------

    def accounts(self) -> dict[str, dict]:
        """Ledger accounts by id, as Sage returns them."""
        if self._accounts is None:
            records = self.client.all("ledger_accounts", {"attributes": "all"})
            self._accounts = {str(a["id"]): a for a in records if a.get("id")}
        return self._accounts

    def account_infos(self) -> dict[str, dict]:
        return {account_id: account_info(a) for account_id, a in self.accounts().items()}

    def _master_row(self, entity: str, record: dict, entity_id: str, name, code, active) -> dict:
        return {
            "tenant_id": self.tenant_id, "source_system": "sage", "entity_type": entity, "entity_id": entity_id,
            "name": name, "fully_qualified_name": None, "code": None if code in (None, "") else str(code),
            "active": active, "parent_id": None,
            "updated_at": parse_timestamp(record.get("updated_at")),
            "record_json": json.dumps(record, sort_keys=True), "source_ref": f"sage:{entity}/{entity_id}",
        }

    def _optional(self, path: str, what: str) -> list[dict] | None:
        try:
            return self.client.all(path, {"attributes": "all"})
        except SageNotPermitted:
            self._note(f"the Sage user's role does not reach {what}; they were not pulled")
        except SageError as exc:
            if exc.status != 404:
                raise
            self._note(f"Sage has no {what} for this business (404); they were not pulled")
        return None

    def pull_master_data(self, store: SnapshotStore) -> dict:
        def active(record: dict) -> bool | None:
            for key in ("is_active", "active"):
                if key in record:
                    return bool(record[key])
            return False if record.get("deleted_at") else None

        lists = {
            "Account": [self._master_row("Account", a, i, a.get("name") or a.get("displayed_as"), a.get("nominal_code"),
                                         a.get("included_in_chart")) for i, a in self.accounts().items()],
            "LedgerAccountType": [self._master_row("LedgerAccountType", t, str(t.get("id") or ""), t.get("displayed_as"),
                                                   None, None) for t in self.client.all("ledger_account_types")],
            "Contact": [self._master_row("Contact", c, str(c.get("id") or ""), c.get("name") or c.get("displayed_as"),
                                         c.get("reference"), active(c))
                        for c in self.client.paged("contacts", {"attributes": "all"})],
        }
        for entity, path, what in (("Product", "products", "products"), ("Service", "services", "services"),
                                   ("TaxRate", "tax_rates", "tax rates"),
                                   ("BankAccount", "bank_accounts", "bank accounts")):
            records = self._optional(path, what)
            if records is not None:
                lists[entity] = [self._master_row(entity, r, str(r.get("id") or ""),
                                                  r.get("description") or r.get("displayed_as") or r.get("name"),
                                                  r.get("item_code") or (str(r["percentage"])
                                                                         if r.get("percentage") is not None else None),
                                                  active(r)) for r in records]
        business = {**self.business(), "financial_settings": self.financial_settings()}
        lists["Business"] = [self._master_row("Business", business, self.account_id,
                                              self.company_settings().name, None, True)]
        return {entity: store.write(self.tenant_id, "master_data", to_table("master_data", rows),
                                    {"entity": entity}, partition=entity)
                for entity, rows in lists.items()}

    # -- general ledger ---------------------------------------------------------------------

    def _ledger(self, from_date: date | None, to_date: date) -> list[dict]:
        params = {"to_date": to_date.isoformat()}
        if from_date is not None:
            params["from_date"] = from_date.isoformat()
        entries = list(self.client.paged("ledger_entries", {**params, "attributes": ENTRY_ATTRIBUTES}))
        transactions = {str(t.get("id")): t
                        for t in self.client.paged("transactions", {**params, "attributes": TRANSACTION_ATTRIBUTES})}
        settings = self.company_settings()
        rows = ledger_rows(entries, transactions, self.account_infos(), self.tenant_id, settings.name,
                           settings.home_currency)
        return [r for r in rows if r["transaction_date"] <= to_date
                and (from_date is None or r["transaction_date"] >= from_date)]

    def pull_general_ledger(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                            full_history: bool = False) -> dict:
        """Ledger months ``start``..``end``. With ``full_history``, every entry up
        to ``end`` is read and earlier months are written too."""
        self._check_basis(basis)
        by_month: dict[str, list[dict]] = defaultdict(list)
        for row in self._ledger(None if full_history else start.replace(day=1), end):
            by_month[f"{row['transaction_date']:%Y-%m}"].append(row)
        months = {f"{m:%Y-%m}" for m in month_starts(start, end)}
        if full_history:
            months |= set(by_month)
        results = {}
        for month in sorted(months):
            first = _first(month)
            partition = f"{basis}.{month}"
            results[partition] = store.write(
                self.tenant_id, "general_ledger", to_table("general_ledger", by_month.get(month, [])),
                {"start_date": first.isoformat(), "end_date": month_end(first).isoformat(),
                 "accounting_method": basis}, partition=partition)
        return results

    def _postings(self, store: SnapshotStore) -> tuple[list[tuple[str, date, object]], dict[str, dict]]:
        """Stored ledger postings, and account details for every account they touch."""
        infos = self.account_infos()
        if not store.current(self.tenant_id, "general_ledger"):
            return [], infos
        table = store.sql(self.tenant_id, "SELECT account_id, transaction_date, debit - credit AS net, account_name, "
                                          "account_type, account_classification FROM general_ledger "
                                          "WHERE source_system = 'sage'")
        postings = []
        for r in table.to_pylist():
            postings.append((r["account_id"], r["transaction_date"], r["net"]))
            if r["account_id"] not in infos:  # an account the ledger_accounts list no longer shows
                infos[r["account_id"]] = account_info({
                    "id": r["account_id"], "name": r["account_name"],
                    "ledger_account_type": {"id": r["account_type"]},
                    "ledger_account_group": {"id": r["account_classification"] or ""}})
        return postings, infos

    # -- trial balance and reports ------------------------------------------------------------

    def pull_trial_balance(self, store: SnapshotStore, as_of: date, basis: str = "Accrual") -> tuple:
        """Computed from the stored ledger, so pull the ledger first."""
        self._check_basis(basis)
        settings = self.company_settings()
        postings, infos = self._postings(store)
        rows = trial_balance_rows(postings, infos, self.tenant_id, as_of, self.year_end(), settings.home_currency)
        return store.write(self.tenant_id, "trial_balance", to_table("trial_balance", rows),
                           {"as_of": as_of.isoformat(), "accounting_method": basis, "computed_from": "general_ledger"})

    def _sage_trial_balance(self, store: SnapshotStore, postings, infos, start: date, end: date) -> tuple | None:
        try:
            body = self.client.get("trial_balance", {"from_date": start.isoformat(), "to_date": end.isoformat()})
        except SageNotPermitted:
            self._note("the Sage user's role does not reach the trial balance report; the ledger was not tied out")
            return None
        except SageError as exc:
            if exc.status not in (400, 404, 422):
                raise
            self._note("Sage's trial_balance endpoint did not answer for this business (Sage documents it for the "
                       "UK, Ireland and Canada); the ledger was not tied out")
            return None
        if not isinstance(body, dict) or "ledger_accounts" not in body:
            self._note("Sage's trial_balance answered in an unexpected shape; the ledger was not tied out")
            return None
        settings = self.company_settings()
        key = report_key("SageTrialBalance", start_date=start.isoformat(), end_date=end.isoformat())
        written = store.write(self.tenant_id, "report_cells",
                              to_table("report_cells", sage_trial_balance_cells(body, self.tenant_id, key, start, end,
                                                                                settings.home_currency)),
                              {"report": "SageTrialBalance", "start_date": start.isoformat(),
                               "end_date": end.isoformat()}, partition=key)
        problems = tie_out(body, postings, infos, start, end)
        if problems:
            self._note(f"Sage's trial balance for {start}..{end} disagrees with the ledger: " + "; ".join(problems))
        return written

    def pull_reports(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                     today: date | None = None) -> dict:
        """P&L and balance sheet by month (from the stored ledger), Sage's own trial
        balance where it has one, AR and AP aging as of ``today``."""
        self._check_basis(basis)
        settings = self.company_settings()
        postings, infos = self._postings(store)
        params = {"start_date": start.isoformat(), "end_date": end.isoformat(), "summarize_column_by": "Month",
                  "accounting_method": basis}
        results = {}
        key = report_key("ProfitAndLoss", **params)
        results["ProfitAndLoss"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", profit_and_loss_cells(postings, infos, self.tenant_id, key, start, end, basis,
                                                           settings.home_currency)),
            {"report": "ProfitAndLoss", **params}, partition=key)
        key = report_key("BalanceSheet", **params)
        results["BalanceSheet"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", balance_sheet_cells(postings, infos, self.tenant_id, key, start, end,
                                                         self.year_end(), basis, settings.home_currency)),
            {"report": "BalanceSheet", **params}, partition=key)
        sage_tb = self._sage_trial_balance(store, postings, infos, start, end)
        if sage_tb is not None:
            results["SageTrialBalance"] = sage_tb

        as_of = today or date.today()
        plan = (("AgedReceivables", "AgedReceivableDetail", "Invoice", "sales_invoices", SALES_INVOICE_ATTRIBUTES,
                 "sales invoices"),
                ("AgedPayables", "AgedPayableDetail", "Bill", "purchase_invoices", PURCHASE_INVOICE_ATTRIBUTES,
                 "purchase invoices"))
        for summary, detail, kind, path, attributes, what in plan:
            try:
                documents = self.client.paged(path, {"attributes": attributes})
                items = open_items(documents, as_of)
            except SageNotPermitted:
                self._note(f"the Sage user's role does not reach {what}; {summary} was not built")
                continue
            except SageError as exc:
                if exc.status != 404:
                    raise
                self._note(f"Sage has no {what} for this business (404); {summary} was not built")
                continue
            for name, build in ((summary, aging_summary_cells), (detail, None)):
                key = report_key(name, report_date=as_of.isoformat())
                rows = (build(items, self.tenant_id, name, key, as_of, settings.home_currency) if build
                        else aging_detail_cells(items, kind, self.tenant_id, name, key, as_of, settings.home_currency))
                results[name] = store.write(self.tenant_id, "report_cells", to_table("report_cells", rows),
                                            {"report": name, "report_date": as_of.isoformat()}, partition=key)
        return results

    # -- the Connector interface --------------------------------------------------------------

    def _budget_note(self) -> None:
        self._note("Sage Accounting's API has no budgets endpoint; budgets were not pulled")

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        settings = self.company_settings()
        self._check_basis(basis)
        today = min(end, date.today())
        master = self.pull_master_data(store)
        ledger = self.pull_general_ledger(store, start, end, basis, full_history=True)
        self._budget_note()
        reports = self.pull_reports(store, start, end, basis, today)
        return {
            "settings": settings,
            "master_data": master,
            "documents": pull_documents(self.client, store, start, end),
            "general_ledger": ledger,
            "reports": reports,
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str] | None:
        """Months of transactions and ledger entries created, changed or deleted
        since ``since``, plus the months the stored ledger holds them in."""
        if not store.current(self.tenant_id, "general_ledger"):
            raise FullSyncRequired("no Sage ledger stored for this business yet")
        stamp = (since if since.tzinfo else since.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        query = {"updated_or_created_since": (stamp - CHANGE_OVERLAP).isoformat(timespec="seconds")}
        months: set[str] = set()
        ids: set[str] = set()
        for t in self.client.paged("transactions", {**query, "attributes": "date,deleted,updated_at"}):
            ids.add(str(t.get("id")))
            if t.get("date"):
                months.add(str(t["date"])[:7])
        for e in self.client.paged("ledger_entries", {**query, "attributes": "date,transaction,deleted"}):
            transaction_id = str((e.get("transaction") or {}).get("id") or "")
            if transaction_id:
                ids.add(transaction_id)
            if e.get("date"):
                months.add(str(e["date"])[:7])
        return months | ledger_months(store, self.tenant_id, ids)

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        self._check_basis(basis)
        ledger = {}
        for first, last in month_runs(m for m in months if _first(m) <= end):
            ledger.update(self.pull_general_ledger(store, first, min(last, end), basis))
        self._budget_note()
        master = self.pull_master_data(store)
        documents = {}
        keys = sorted(set(m for m in months if _first(m) <= end))
        if keys:
            first = _first(keys[0])
            year, month = int(keys[-1][:4]), int(keys[-1][5:7])
            last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
            documents = pull_documents(self.client, store, first, min(last, end))
        return {
            "settings": self.company_settings(),
            "master_data": master,
            "documents": documents,
            "general_ledger": ledger,
            "reports": self.pull_reports(store, history_start, end, basis, today),
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }

