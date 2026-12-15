"""Business Central as a :class:`~yoraito_core.connectors.base.Connector`. Read-only.

What it pulls, and from where (API v2.0, resource pages on Microsoft Learn, checked 14 Dec 2026):

* settings: ``companyInformation`` (``displayName``, ``currencyCode``, ``currentFiscalYearStartDate``);
* master data: ``accounts`` (``number``, ``displayName``, ``category`` Assets / Liabilities / Equity / Income /
  CostOfGoodsSold / Expense, ``subCategory``, ``accountType`` Posting / Heading / Total / Begin-Total / End-Total,
  ``blocked``) and ``accountingPeriods``;
* general ledger: ``generalLedgerEntries`` (``entryNumber``, ``postingDate``, ``documentNumber``,
  ``documentType``, ``accountId``, ``accountNumber``, ``description``, ``debitAmount``, ``creditAmount``,
  ``lastModifiedDateTime``), filtered by ``postingDate`` and written by month into ``"{basis}.{YYYY-MM}"``
  partitions. A full sync reads the whole history so balance-sheet balances are complete;
* trial balance, P&L by month and balance sheet by month: computed from the stored ledger with the same code the
  Sage connector uses, relabelled as Business Central.

Not pulled yet, and listed in the result's ``notes``: budgets (API v2.0 has no G/L budget resource), documents
and AR/AP aging (the ``salesInvoices`` / ``purchaseInvoices`` and aged-report resources can be added the same way).

Change tracking: ledger entries are never edited or deleted in Business Central (a correction is a new, reversing
entry), so :meth:`BusinessCentralConnector.changed_months` lists the posting months of entries whose
``lastModifiedDateTime`` is after the last sync. Business Central keeps one set of books on the accrual basis.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from ...ledger import to_table
from ...storage import SnapshotStore
from ..base import CompanySettings, FullSyncRequired
from ..quickbooks.pull import report_key
from ..sage.connector import month_runs
from ..sage.reports import (
    balance_sheet_cells, fiscal_start_month, month_end, month_starts, parse_timestamp, profit_and_loss_cells,
    trial_balance_rows,
)
from .client import BusinessCentralClient

SOURCE = "businesscentral"
CHANGE_OVERLAP = timedelta(minutes=5)
CLASSIFICATION = {"assets": "Asset", "liabilities": "Liability", "equity": "Equity", "income": "Revenue",
                  "costofgoodssold": "Expense", "expense": "Expense"}
PNL_SECTION = {"income": "Income", "costofgoodssold": "Cost of Goods Sold", "expense": "Expenses"}
ENTRY_FIELDS = ("id,entryNumber,postingDate,documentNumber,documentType,accountId,accountNumber,description,"
                "debitAmount,creditAmount,lastModifiedDateTime")


def tenant_id_for(company_id: str) -> str:
    return f"bc-{company_id}"


def _key(value) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def account_info(account: dict) -> dict:
    """The fields the ledger and reports need from an ``accounts`` record."""
    category = _key(account.get("category"))
    cls = CLASSIFICATION.get(category)
    sub = str(account.get("subCategory") or "")
    words = sub.lower()
    if cls == "Asset":
        bs = ("Assets", "Fixed Assets") if "fixed" in words else (
            ("Assets", "Current Assets") if any(w in words for w in ("current", "cash", "receivable", "inventor",
                                                                      "prepaid")) else ("Assets", "Other Assets"))
    elif cls == "Liability":
        bs = ("Liabilities and Equity", "Liabilities",
              "Long-Term Liabilities" if "long" in words else "Current Liabilities")
    elif cls == "Equity":
        bs = ("Liabilities and Equity", "Equity")
    else:
        bs = None
    return {
        "id": str(account.get("id") or ""),
        "name": account.get("displayName") or account.get("number") or "",
        "code": None if account.get("number") in (None, "") else str(account["number"]),
        "type_id": str(account.get("category") or "") or None,
        "type_name": sub or None,
        "classification": cls,
        "pnl_section": PNL_SECTION.get(category) if cls in ("Revenue", "Expense") else None,
        "bs_section": bs,
    }


def _relabel(rows: list[dict]) -> list[dict]:
    """The Sage report builders stamp their own source; these rows came from Business Central."""
    for row in rows:
        row["source_system"] = SOURCE
        ref = row.get("source_ref") or ""
        if ref.startswith("sage:"):
            row["source_ref"] = SOURCE + ref[4:]
    return rows


def _amount(value) -> Decimal:
    if value in (None, ""):
        return Decimal(0)
    return Decimal(str(value))


def _first(month: str) -> date:
    return date(int(month[:4]), int(month[5:7]), 1)


class BusinessCentralConnector:
    provider = SOURCE

    def __init__(self, client: BusinessCentralClient, company_name: str | None = None) -> None:
        self.client = client
        self.account_id = client.company_id
        self._company_name = company_name
        self._info: dict | None = None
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

    def company_information(self) -> dict:
        if self._info is None:
            body = self.client.get("companyInformation")
            values = body.get("value") if isinstance(body, dict) else None
            self._info = (values[0] if values else body) or {}
        return self._info

    def fiscal_year_start(self) -> date:
        value = self.company_information().get("currentFiscalYearStartDate")
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            self._note("companyInformation has no currentFiscalYearStartDate; a January year start was assumed")
            return date(date.today().year, 1, 1)

    def year_end(self) -> date:
        start = self.fiscal_year_start()
        return date(start.year + 1, start.month, start.day) - timedelta(days=1)

    def company_settings(self) -> CompanySettings:
        if self._settings is None:
            info = self.company_information()
            self._settings = CompanySettings(
                name=info.get("displayName") or self._company_name or self.account_id,
                home_currency=str(info.get("currencyCode") or ""),
                multicurrency=False, class_tracking=False, location_tracking=False,
                fiscal_year_start_month=fiscal_start_month(self.year_end()),
            )
        return self._settings

    @staticmethod
    def _check_basis(basis: str) -> None:
        if basis != "Accrual":
            raise ValueError("Business Central keeps its books on the accrual basis; Cash is not available")

    # -- master data ------------------------------------------------------------------------

    def accounts(self) -> dict[str, dict]:
        if self._accounts is None:
            self._accounts = {str(a["id"]): a for a in self.client.all("accounts") if a.get("id")}
        return self._accounts

    def account_infos(self) -> dict[str, dict]:
        return {account_id: account_info(a) for account_id, a in self.accounts().items()}

    def _master_row(self, entity: str, record: dict, entity_id: str, name, code, active) -> dict:
        return {
            "tenant_id": self.tenant_id, "source_system": SOURCE, "entity_type": entity, "entity_id": entity_id,
            "name": name, "fully_qualified_name": None, "code": None if code in (None, "") else str(code),
            "active": active, "parent_id": None,
            "updated_at": parse_timestamp(record.get("lastModifiedDateTime")),
            "record_json": json.dumps(record, sort_keys=True, default=str),
            "source_ref": f"{SOURCE}:{entity}/{entity_id}",
        }

    def pull_master_data(self, store: SnapshotStore) -> dict:
        lists = {
            "Account": [self._master_row("Account", a, i, a.get("displayName"), a.get("number"), not a.get("blocked"))
                        for i, a in self.accounts().items()],
            "AccountingPeriod": [self._master_row("AccountingPeriod", p, str(p.get("id") or p.get("startingDate")),
                                                  p.get("name"), p.get("startingDate"), not p.get("closed"))
                                 for p in self.client.all("accountingPeriods")],
            "Company": [self._master_row("Company", self.company_information(), self.account_id,
                                         self.company_settings().name, None, True)],
        }
        return {entity: store.write(self.tenant_id, "master_data", to_table("master_data", rows),
                                    {"entity": entity}, partition=entity)
                for entity, rows in lists.items()}

    # -- general ledger ---------------------------------------------------------------------

    def ledger_rows(self, entries: Iterable[dict]) -> list[dict]:
        infos = self.account_infos()
        by_number = {info["code"]: info for info in infos.values() if info.get("code")}
        settings = self.company_settings()
        rows = []
        for entry in entries:
            day = entry.get("postingDate")
            if not day:
                continue
            day = date.fromisoformat(str(day)[:10])
            account_id = str(entry.get("accountId") or "")
            info = infos.get(account_id) or by_number.get(str(entry.get("accountNumber") or "")) or {}
            account_id = account_id or info.get("id") or str(entry.get("accountNumber") or "")
            debit, credit = _amount(entry.get("debitAmount")), _amount(entry.get("creditAmount"))
            if debit < 0:
                debit, credit = Decimal(0), credit - debit
            if credit < 0:
                debit, credit = debit - credit, Decimal(0)
            number = str(entry.get("entryNumber") or entry.get("id") or "")
            document = str(entry.get("documentNumber") or "").strip()
            rows.append({
                "tenant_id": self.tenant_id, "source_system": SOURCE,
                # API v2.0 does not expose the entry's transaction number; the document number groups its lines.
                "transaction_id": f"{document}@{day.isoformat()}" if document else f"entry-{number}",
                "transaction_type": str(entry.get("documentType") or "").strip() or "unknown",
                "line_item_id": number, "transaction_date": day, "posting_date": None,
                "doc_number": document or None,
                "account_id": account_id, "account_code": info.get("code") or entry.get("accountNumber"),
                "account_name": info.get("name") or entry.get("accountNumber") or account_id,
                "account_type": info.get("type_id") or "unknown", "account_sub_type": info.get("type_name"),
                "account_classification": info.get("classification"),
                "debit": debit, "credit": credit, "amount": debit - credit,
                "currency": settings.home_currency, "transaction_currency": None, "exchange_rate": None,
                "entity_name": settings.name, "contact_type": None, "contact_id": None, "contact_name": None,
                "class_id": None, "class_name": None, "location_id": None, "location_name": None,
                "memo": entry.get("description") or None, "is_adjustment": None, "is_deleted": False,
                "updated_at": parse_timestamp(entry.get("lastModifiedDateTime")),
                "source_ref": f"{SOURCE}:generalLedgerEntries/{entry.get('id') or number}",
            })
        return rows

    def _entries(self, from_date: date | None, to_date: date) -> list[dict]:
        where = f"postingDate le {to_date.isoformat()}"
        if from_date is not None:
            where = f"postingDate ge {from_date.isoformat()} and " + where
        return self.client.all("generalLedgerEntries", {"$filter": where, "$select": ENTRY_FIELDS})

    def pull_general_ledger(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                            full_history: bool = False) -> dict:
        self._check_basis(basis)
        by_month: dict[str, list[dict]] = defaultdict(list)
        for row in self.ledger_rows(self._entries(None if full_history else start.replace(day=1), end)):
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

    def _postings(self, store: SnapshotStore):
        infos = self.account_infos()
        if not store.current(self.tenant_id, "general_ledger"):
            return [], infos
        table = store.sql(self.tenant_id, "SELECT account_id, transaction_date, debit - credit AS net, account_code, "  # nosec B608
                                          "account_name, account_type, account_classification FROM general_ledger "
                                          f"WHERE source_system = '{SOURCE}'")
        postings = []
        for r in table.to_pylist():
            postings.append((r["account_id"], r["transaction_date"], r["net"]))
            if r["account_id"] not in infos:  # an account no longer listed
                infos[r["account_id"]] = {"id": r["account_id"], "name": r["account_name"], "code": r["account_code"],
                                          "type_id": r["account_type"], "type_name": None,
                                          "classification": r["account_classification"],
                                          "pnl_section": None, "bs_section": None}
        return postings, infos

    # -- trial balance and reports ------------------------------------------------------------

    def pull_trial_balance(self, store: SnapshotStore, as_of: date, basis: str = "Accrual") -> tuple:
        """Computed from the stored ledger, so pull the ledger first."""
        self._check_basis(basis)
        postings, infos = self._postings(store)
        rows = _relabel(trial_balance_rows(postings, infos, self.tenant_id, as_of, self.year_end(),
                                           self.company_settings().home_currency))
        return store.write(self.tenant_id, "trial_balance", to_table("trial_balance", rows),
                           {"as_of": as_of.isoformat(), "accounting_method": basis, "computed_from": "general_ledger"})

    def pull_reports(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        self._check_basis(basis)
        currency = self.company_settings().home_currency
        postings, infos = self._postings(store)
        params = {"start_date": start.isoformat(), "end_date": end.isoformat(), "summarize_column_by": "Month",
                  "accounting_method": basis}
        results = {}
        key = report_key("ProfitAndLoss", **params)
        results["ProfitAndLoss"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", _relabel(profit_and_loss_cells(postings, infos, self.tenant_id, key, start, end,
                                                                    basis, currency))),
            {"report": "ProfitAndLoss", **params}, partition=key)
        key = report_key("BalanceSheet", **params)
        results["BalanceSheet"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", _relabel(balance_sheet_cells(postings, infos, self.tenant_id, key, start, end,
                                                                  self.year_end(), basis, currency))),
            {"report": "BalanceSheet", **params}, partition=key)
        return results

    # -- the Connector interface --------------------------------------------------------------

    def _not_yet(self) -> None:
        self._note("Business Central API v2.0 has no G/L budget resource; budgets were not pulled")
        self._note("documents and AR/AP aging are not pulled from Business Central yet")

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        self._check_basis(basis)
        settings = self.company_settings()
        today = min(end, date.today())
        master = self.pull_master_data(store)
        ledger = self.pull_general_ledger(store, start, end, basis, full_history=True)
        self._not_yet()
        return {
            "settings": settings, "master_data": master, "documents": {}, "general_ledger": ledger,
            "reports": self.pull_reports(store, start, end, basis),
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str] | None:
        if not store.current(self.tenant_id, "general_ledger"):
            raise FullSyncRequired("no Business Central ledger stored for this company yet")
        stamp = (since if since.tzinfo else since.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        after = (stamp - CHANGE_OVERLAP).strftime("%Y-%m-%dT%H:%M:%SZ")
        entries = self.client.all("generalLedgerEntries", {"$filter": f"lastModifiedDateTime gt {after}",
                                                           "$select": "postingDate"})
        return {str(e["postingDate"])[:7] for e in entries if e.get("postingDate")}

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        self._check_basis(basis)
        ledger = {}
        for first, last in month_runs(m for m in months if _first(m) <= end):
            ledger.update(self.pull_general_ledger(store, first, min(last, end), basis))
        self._not_yet()
        return {
            "settings": self.company_settings(), "master_data": self.pull_master_data(store), "documents": {},
            "general_ledger": ledger, "reports": self.pull_reports(store, history_start, end, basis),
            "trial_balance": self.pull_trial_balance(store, today, basis), "notes": list(self.notes),
        }
