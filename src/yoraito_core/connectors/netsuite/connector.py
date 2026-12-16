"""NetSuite as a :class:`~yoraito_core.connectors.base.Connector`.

Everything is read with SuiteQL over REST web services (:mod:`.client`), with
the ``rest_webservices`` scope only.

**Subsidiaries.** In a OneWorld account each subsidiary keeps its books in
its own base currency, and ``TransactionAccountingLine`` amounts are in the
base currency of the line's subsidiary. Adding lines of subsidiaries with
different currencies gives a number in no currency, and a consolidated view
needs NetSuite's consolidated exchange rates and eliminations, which raw
ledger lines do not carry. So each subsidiary is its own tenant,
``netsuite-<account>-<subsidiary id>``: every ledger, aging and change query
filters on ``TransactionLine.subsidiary``, and amounts are in that
subsidiary's currency, so its trial balance balances on its own.
:func:`connections` lists the tenants an account has. Name lists (accounts,
customers, vendors, items, currencies) are shared across subsidiaries in
NetSuite (an account or customer can belong to several), so master data is
the account's whole list in every tenant. An account without OneWorld is one
tenant, ``netsuite-<account>``, with no subsidiary filter.

**Currency.** Ledger amounts are the subsidiary's (or company's) base
currency, from ``TransactionAccountingLine.debit``/``credit``; the
transaction's own currency and exchange rate are kept beside them.

**Accounting books.** With Multi-Book Accounting a line has one
``TransactionAccountingLine`` per book; only the primary book is read
(``accountingbook.isprimary``). If the book list cannot be read, no book
filter is applied and a line that comes back twice stops the pull.

**Balances.** The trial balance, P&L by month and balance sheet by month are
computed from the stored ledger (see :mod:`.reports`); a full sync reads the
whole history so balance-sheet balances are complete. Months are calendar
months of the transaction date. NetSuite's own reports group by posting
period; a line dated outside its posting period is reported in a note.
Accrual basis only. Budgets are read from ``Budgets`` and ``BudgetsMachine``
(one header per account and year, one row per month); the role needs
"Transactions - Set Up Budgets" to read them.

**Change tracking.** ``changed_months`` combines two checks:

* transactions whose ``lastmodifieddate`` is at or after the last sync (less
  a day, because SuiteQL compares date-times in the account's time zone and
  the docs do not say which), their months and the months the stored ledger
  holds them in;
* per-month line counts and gross amounts from NetSuite against the stored
  ledger. That catches deleted transactions, which ``lastmodifieddate``
  cannot show, and anything a last-modified date misses.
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
from .client import NetSuiteClient, NetSuiteError, SuiteQLTooManyResults
from .documents import pull_documents
from .reports import (
    aging_detail_cells,
    aging_summary_cells,
    account_name,
    amount,
    balance_sheet_cells,
    budget_rows,
    flag,
    iso_date,
    ledger_rows,
    month_end,
    month_starts,
    open_items,
    outside_period,
    profit_and_loss_cells,
    trial_balance_rows,
)

# The posting lines of one tenant. Statistical and non-posting accounts hold
# units and orders, not money.
LEDGER_FROM = (
    " FROM transactionaccountingline tal, transactionline tl, transaction t, account a"
    " WHERE tl.transaction = tal.transaction AND tl.id = tal.transactionline AND t.id = tal.transaction"
    " AND a.id = tal.account AND tal.posting = 'T' AND UPPER(a.accttype) NOT IN ('STAT', 'NONPOSTING')"
)
LEDGER_SELECT = (
    "SELECT t.id AS tran_id, t.tranid AS tranid, t.type AS tran_type, BUILTIN.DF(t.type) AS tran_type_name,"
    " t.recordtype AS record_type, TO_CHAR(t.trandate, 'YYYY-MM-DD') AS trandate, t.postingperiod AS period,"
    " t.currency AS currency, t.exchangerate AS exchangerate, t.memo AS tran_memo, t.entity AS tran_entity,"
    " BUILTIN.DF(t.entity) AS tran_entity_name, tl.id AS line_id, tl.memo AS line_memo,"
    " tl.entity AS line_entity, BUILTIN.DF(tl.entity) AS line_entity_name, tl.class AS class_id,"
    " BUILTIN.DF(tl.class) AS class_name, tl.location AS location_id, BUILTIN.DF(tl.location) AS location_name,"
    " tl.department AS department_id, BUILTIN.DF(tl.department) AS department_name,"
    " tal.account AS account, tal.debit AS debit, tal.credit AS credit"
)
MASTER_TABLES = (  # (entity, SuiteQL record)
    ("Account", "account"), ("Customer", "customer"), ("Vendor", "vendor"), ("Item", "item"),
    ("Employee", "employee"), ("Department", "department"), ("Class", "classification"),
    ("Location", "location"), ("Currency", "currency"),
)
BUDGET_SQL = (
    "SELECT b.id AS header_id, b.year AS year_id, BUILTIN.DF(b.year) AS year_name,"
    " b.category AS category_id, BUILTIN.DF(b.category) AS category_name,"
    " b.account AS account_id, BUILTIN.DF(b.account) AS account_name,"
    " b.subsidiary AS subsidiary_id, b.class AS class_id, b.department AS department_id,"
    " b.location AS location_id, b.customer AS customer_id, b.accountingbook AS book_id,"
    " bm.period AS period_id, TO_CHAR(p.startdate, 'YYYY-MM-DD') AS period_start, bm.amount AS amount"
    " FROM budgets b, budgetsmachine bm, accountingperiod p"
    " WHERE bm.budget = b.id AND p.id = bm.period"
)
AGING = (  # (report, detail report, transaction type, label)
    ("AgedReceivables", "AgedReceivableDetail", "CustInvc", "Invoice"),
    ("AgedPayables", "AgedPayableDetail", "VendBill", "Bill"),
)


def tenant_id_for(account_id: str, subsidiary_id: str | None = None) -> str:
    return f"netsuite-{account_id}" + (f"-{subsidiary_id}" if subsidiary_id else "")


def _d(day: date) -> str:
    """A date literal; built from a ``date``, so nothing else can reach the SQL."""
    return f"TO_DATE('{day.isoformat()}', 'YYYY-MM-DD')"


def _id(value) -> str:
    """A NetSuite internal id, checked to be a number before it goes into SQL."""
    text = str(value).strip()
    if not text.lstrip("-").isdigit():
        raise ValueError(f"not a NetSuite internal id: {value!r}")
    return text


def _month(value: str) -> date:
    return date(int(value[:4]), int(value[5:7]), 1)


def _check_basis(basis: str) -> None:
    if basis != "Accrual":
        raise ValueError("NetSuite ledger lines are on the accrual basis; cash basis is not available")


def _subsidiaries(client: NetSuiteClient) -> list[dict]:
    """The account's subsidiaries; empty without OneWorld (the record does not exist then)."""
    try:
        return client.all("SELECT * FROM subsidiary ORDER BY id")
    except NetSuiteError as exc:
        if exc.status == 400:
            return []
        raise


def connections(client: NetSuiteClient) -> list[dict]:
    """The tenants of a NetSuite account: one per active, non-elimination
    subsidiary with OneWorld, else one for the whole account."""
    subs = [s for s in _subsidiaries(client) if not flag(s.get("iselimination")) and not flag(s.get("isinactive"))]
    if len(subs) <= 1:
        return [{"subsidiary_id": None, "name": subs[0].get("name") if subs else None,
                 "tenant_id": tenant_id_for(client.account_id)}]
    return [{"subsidiary_id": str(s["id"]), "name": s.get("name"),
             "tenant_id": tenant_id_for(client.account_id, str(s["id"]))} for s in subs]


class NetSuiteConnector:
    provider = "netsuite"

    def __init__(self, client: NetSuiteClient, subsidiary_id: str | None = None,
                 company_name: str | None = None) -> None:
        self.client = client
        self.account_id = client.account_id
        self.subsidiary_id = _id(subsidiary_id) if subsidiary_id is not None else None
        self.company_name = company_name
        self.notes: list[str] = []
        self._settings: CompanySettings | None = None
        self._subs: list[dict] | None = None
        self._currencies: dict[str, dict] | None = None
        self._accounts: dict[str, dict] | None = None
        self._periods: dict[str, dict] | None = None
        self._book: str | None = None
        self._book_read = False

    @property
    def tenant_id(self) -> str:
        return tenant_id_for(self.account_id, self.subsidiary_id)

    def _note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    # -- lookups --------------------------------------------------------------------------

    def subsidiaries(self) -> list[dict]:
        if self._subs is None:
            self._subs = _subsidiaries(self.client)
        return self._subs

    def currencies(self) -> dict[str, dict]:
        if self._currencies is None:
            self._currencies = {str(c["id"]): c for c in self.client.all("SELECT * FROM currency ORDER BY id")}
        return self._currencies

    def _symbols(self) -> dict[str, str]:
        return {k: str(v.get("symbol") or v.get("name") or k) for k, v in self.currencies().items()}

    def accounts(self) -> dict[str, dict]:
        if self._accounts is None:
            self._accounts = {str(a["id"]): a for a in self.client.all("SELECT * FROM account ORDER BY id")}
        return self._accounts

    def periods(self) -> dict[str, dict]:
        if self._periods is None:
            rows = self.client.all(
                "SELECT id, periodname, TO_CHAR(startdate, 'YYYY-MM-DD') AS startdate,"
                " TO_CHAR(enddate, 'YYYY-MM-DD') AS enddate, isyear, isquarter, isadjust, isposting, closed,"
                " fiscalcalendar, parent FROM accountingperiod ORDER BY id")
            self._periods = {str(p["id"]): p for p in rows}
        return self._periods

    def primary_book(self) -> str | None:
        if not self._book_read:
            self._book_read = True
            try:
                books = self.client.all("SELECT id, isprimary FROM accountingbook ORDER BY id")
            except NetSuiteError as exc:
                if exc.status not in (400, 403):
                    raise
                books = []
            primary = [b for b in books if flag(b.get("isprimary"))]
            self._book = _id(primary[0]["id"]) if primary else None
            if self._book is None:
                self._note("NetSuite's accounting books could not be read; ledger lines are not filtered by book")
        return self._book

    def _scope(self) -> str:
        """The tenant's filter on ``tal`` (accounting book) and ``tl`` (subsidiary)."""
        sql = ""
        book = self.primary_book()
        if book:
            sql += f" AND tal.accountingbook = {book}"
        if self.subsidiary_id:
            sql += f" AND tl.subsidiary = {self.subsidiary_id}"
        return sql

    def _has_rows(self, record: str) -> bool:
        """Whether a list (classes, locations) has entries; False if the feature is off."""
        try:
            return bool(self.client.page(f"SELECT id FROM {record} ORDER BY id", 1).get("items"))  # nosec B608 - record is a fixed SuiteQL table name from this module, never input
        except NetSuiteError as exc:
            if exc.status == 400:
                return False
            raise

    def _fiscal_start_month(self, calendar: str | None, today: date) -> int:
        years = [p for p in self.periods().values() if flag(p.get("isyear")) and iso_date(p.get("startdate"))]
        if calendar and any(str(p.get("fiscalcalendar") or "") == calendar for p in years):
            years = [p for p in years if str(p.get("fiscalcalendar") or "") == calendar]
        if not years:
            return 1
        current = [p for p in years if iso_date(p["startdate"]) <= today <= (iso_date(p.get("enddate")) or today)]
        chosen = current[0] if current else max(years, key=lambda p: iso_date(p["startdate"]))
        return iso_date(chosen["startdate"]).month

    # -- settings and master data -------------------------------------------------------

    def company_settings(self) -> CompanySettings:
        if self._settings is not None:
            return self._settings
        subs = self.subsidiaries()
        symbols = self._symbols()
        active_currencies = [c for c in self.currencies().values() if not flag(c.get("isinactive"))]
        if self.subsidiary_id:
            matches = [s for s in subs if str(s.get("id")) == self.subsidiary_id]
            if not matches:
                raise ValueError(f"NetSuite account {self.account_id} has no subsidiary {self.subsidiary_id}")
            sub = matches[0]
            name = self.company_name or sub.get("name") or sub.get("fullname") or self.tenant_id
            home = symbols.get(str(sub.get("currency") or ""), "")
            calendar = str(sub.get("fiscalcalendar") or "") or None
        else:
            active = [s for s in subs if not flag(s.get("iselimination")) and not flag(s.get("isinactive"))]
            if len(active) > 1:
                raise ValueError(f"NetSuite account {self.account_id} is OneWorld with {len(active)} subsidiaries; "
                                 "connect each one (see connections())")
            bases = sorted({symbols[k] for k, c in self.currencies().items() if flag(c.get("isbasecurrency"))})
            if not subs and len(bases) > 1:
                raise NetSuiteError(403, f"several base currencies ({', '.join(bases)}) but no readable subsidiaries; "
                                         "the role needs permission to view subsidiaries")
            sub = active[0] if active else {}
            home = symbols.get(str(sub.get("currency") or ""), "") or (bases[0] if bases else "")
            name = self.company_name or sub.get("name") or f"NetSuite {self.account_id}"
            calendar = str(sub.get("fiscalcalendar") or "") or None
        self._settings = CompanySettings(
            name=name,
            home_currency=home,
            multicurrency=len(active_currencies) > 1,
            class_tracking=self._has_rows("classification"),
            location_tracking=self._has_rows("location"),
            fiscal_year_start_month=self._fiscal_start_month(calendar, date.today()),
        )
        return self._settings

    def _master_row(self, entity: str, record: dict, name: str | None, code: str | None,
                    full_name: str | None = None) -> dict:
        entity_id = str(record.get("id") or "")
        inactive = flag(record.get("isinactive"))
        return {
            "tenant_id": self.tenant_id, "source_system": "netsuite", "entity_type": entity, "entity_id": entity_id,
            "name": name, "fully_qualified_name": full_name or None, "code": code or None,
            "active": None if inactive is None else not inactive,
            "parent_id": str(record["parent"]) if record.get("parent") else None, "updated_at": None,
            "record_json": json.dumps(record, sort_keys=True, default=str),
            "source_ref": f"netsuite:{entity.lower()}/{entity_id}",
        }

    def pull_master_data(self, store: SnapshotStore) -> dict:
        lists: dict[str, list[dict]] = {}
        for entity, record in MASTER_TABLES:
            if entity == "Account":
                records = list(self.accounts().values())
            elif entity == "Currency":
                records = list(self.currencies().values())
            else:
                try:
                    records = self.client.all(f"SELECT * FROM {record} ORDER BY id")  # nosec B608 - record comes from the fixed MASTER_TABLES list
                except NetSuiteError as exc:
                    if exc.status not in (400, 403):
                        raise
                    self._note(f"NetSuite's {entity} list could not be read ({exc}); it was not pulled")
                    continue
            lists[entity] = [self._row(entity, r) for r in records]
        if self.subsidiaries():
            lists["Subsidiary"] = [self._row("Subsidiary", s) for s in self.subsidiaries()]
        lists["AccountingPeriod"] = [self._row("AccountingPeriod", p) for p in self.periods().values()]
        return {entity: store.write(self.tenant_id, "master_data", to_table("master_data", rows),
                                    {"entity": entity}, partition=entity)
                for entity, rows in lists.items()}

    def _row(self, entity: str, r: dict) -> dict:
        if entity == "Account":
            return self._master_row(entity, r, account_name(r, str(r.get("id"))), r.get("acctnumber"),
                                    r.get("displaynamewithhierarchy") or r.get("fullname"))
        if entity in ("Customer", "Vendor"):
            return self._master_row(entity, r, r.get("companyname") or r.get("altname") or r.get("entityid"),
                                    r.get("entityid"))
        if entity == "Item":
            return self._master_row(entity, r, r.get("displayname") or r.get("itemid"), r.get("itemid"),
                                    r.get("fullname"))
        if entity == "Currency":
            return self._master_row(entity, r, r.get("name"), r.get("symbol"))
        if entity == "Employee":
            full = " ".join(part for part in (r.get("firstname"), r.get("lastname")) if part)
            return self._master_row(entity, r, r.get("entityid") or full or r.get("id"), None, full or None)
        if entity in ("Department", "Class", "Location"):
            return self._master_row(entity, r, r.get("name"), None, r.get("fullname"))
        if entity == "Subsidiary":
            return self._master_row(entity, r, r.get("name"), None, r.get("fullname"))
        return self._master_row(entity, r, r.get("periodname"), None)

    # -- general ledger -----------------------------------------------------------------

    def month_totals(self, end: date, start: date | None = None) -> dict[str, tuple[int, object]]:
        """Per month up to ``end`` (from ``start``, else all history): posting
        lines and their gross amount (sum of |debit - credit|)."""
        sql = ("SELECT TO_CHAR(t.trandate, 'YYYY-MM') AS ym, COUNT(*) AS lines,"
               " SUM(ABS(NVL(tal.debit, 0) - NVL(tal.credit, 0))) AS gross" + LEDGER_FROM + self._scope()
               + (f" AND t.trandate >= {_d(start)}" if start else "") + f" AND t.trandate <= {_d(end)}"
               " GROUP BY TO_CHAR(t.trandate, 'YYYY-MM') ORDER BY TO_CHAR(t.trandate, 'YYYY-MM')")
        return {str(r["ym"]): (int(amount(r.get("lines"))), amount(r.get("gross"))) for r in self.client.query(sql)}

    def _fetch(self, first: date, last: date) -> list[dict]:
        """Ledger lines dated ``first``..``last``; a range over SuiteQL's row cap is split in two."""
        sql = (LEDGER_SELECT + LEDGER_FROM + self._scope()
               + f" AND t.trandate >= {_d(first)} AND t.trandate <= {_d(last)} ORDER BY t.id, tl.id")
        try:
            return self.client.all(sql)
        except SuiteQLTooManyResults:
            if first >= last:
                raise
            middle = date.fromordinal(first.toordinal() + (last - first).days // 2)
            return self._fetch(first, middle) + self._fetch(middle + timedelta(days=1), last)

    def _ranges(self, months: list[str], totals: dict) -> list[tuple[str, str]]:
        """Consecutive months grouped so each query stays under SuiteQL's row cap."""
        budget = max(1, int(self.client.max_results * 0.9))
        ranges: list[list] = []
        for month in sorted(months):
            lines = totals.get(month, (0,))[0]
            last = ranges[-1] if ranges else None
            follows = last is not None and _month(month) == month_end(_month(last[1])) + timedelta(days=1)
            if follows and last[2] + lines <= budget:
                last[1], last[2] = month, last[2] + lines
            else:
                ranges.append([month, month, lines])
        return [(a, b) for a, b, _ in ranges]

    def _pull_months(self, store: SnapshotStore, months: Iterable[str], end: date, basis: str,
                     totals: dict | None = None) -> dict:
        settings = self.company_settings()
        months = sorted({m for m in months if m <= f"{end:%Y-%m}"})
        if not months:
            return {}
        if totals is None:
            totals = self.month_totals(end, _month(months[0]))
        wanted = [m for m in months if totals.get(m, (0,))[0]]
        by_month: dict[str, list[dict]] = defaultdict(list)
        seen: set[str] = set()
        outside: dict[str, int] = defaultdict(int)
        for first, last in self._ranges(wanted, totals):
            items = self._fetch(_month(first), min(month_end(_month(last)), end))
            for month, count in outside_period(items, self.periods()).items():
                outside[month] += count
            for row in ledger_rows(items, self.accounts(), self.periods(), self._symbols(), self.tenant_id,
                                   settings.name, settings.home_currency):
                if row["line_item_id"] in seen:
                    raise NetSuiteError(0, f"ledger line {row['line_item_id']} came back twice; is Multi-Book "
                                           "Accounting on without a readable primary book?")
                seen.add(row["line_item_id"])
                by_month[f"{row['transaction_date']:%Y-%m}"].append(row)
        if outside:
            listed = ", ".join(f"{m} ({n})" for m, n in sorted(outside.items()))
            self._note(f"ledger lines dated outside their posting period: {listed}; NetSuite's own reports show "
                       "them in the posting period, the computed reports by transaction date")
        results = {}
        for month in months:
            first = _month(month)
            partition = f"{basis}.{month}"
            results[partition] = store.write(
                self.tenant_id, "general_ledger", to_table("general_ledger", by_month.get(month, [])),
                {"start_date": first.isoformat(), "end_date": month_end(first).isoformat(),
                 "accounting_method": basis}, partition=partition)
        return results

    def pull_general_ledger(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                            full_history: bool = False) -> dict:
        """Ledger months ``start``..``end``. With ``full_history``, every earlier
        month with posting lines is written too."""
        _check_basis(basis)
        months = {f"{m:%Y-%m}" for m in month_starts(start, end)}
        totals = None
        if full_history:
            totals = self.month_totals(end)
            months |= set(totals)
        return self._pull_months(store, months, end, basis, totals)

    # -- trial balance and reports --------------------------------------------------------

    def _postings(self, store: SnapshotStore) -> list[tuple[str, date, object]]:
        if not store.current(self.tenant_id, "general_ledger"):
            return []
        table = store.sql(self.tenant_id, "SELECT account_id, transaction_date, debit - credit AS net "
                                          "FROM general_ledger WHERE source_system = 'netsuite'")
        return [(r["account_id"], r["transaction_date"], r["net"]) for r in table.to_pylist()]

    def pull_trial_balance(self, store: SnapshotStore, as_of: date, basis: str = "Accrual") -> tuple:
        """Computed from the stored ledger, so pull the ledger first."""
        _check_basis(basis)
        settings = self.company_settings()
        rows = trial_balance_rows(self._postings(store), self.accounts(), self.tenant_id, as_of,
                                  settings.fiscal_year_start_month, settings.home_currency)
        return store.write(self.tenant_id, "trial_balance", to_table("trial_balance", rows),
                           {"as_of": as_of.isoformat(), "accounting_method": basis, "computed_from": "general_ledger"})

    def open_documents(self, tran_type: str) -> list[dict]:
        """Posted, unvoided invoices or bills with an open amount on their A/R or A/P line."""
        if tran_type not in ("CustInvc", "VendBill"):
            raise ValueError(tran_type)
        sql = ("SELECT t.id AS tran_id, t.tranid AS tranid, TO_CHAR(t.trandate, 'YYYY-MM-DD') AS trandate,"  # nosec B608 - tran_type is checked against CustInvc/VendBill above; ids go through _id()
               " TO_CHAR(t.duedate, 'YYYY-MM-DD') AS duedate, t.entity AS entity,"
               " BUILTIN.DF(t.entity) AS entity_name, tal.amount AS amount, tal.amountunpaid AS amountunpaid"
               " FROM transaction t, transactionline tl, transactionaccountingline tal"
               " WHERE tl.transaction = t.id AND tl.mainline = 'T' AND tal.transaction = tl.transaction"
               " AND tal.transactionline = tl.id AND t.posting = 'T' AND t.voided = 'F'"
               f" AND t.type = '{tran_type}' AND tal.amountunpaid <> 0" + self._scope() + " ORDER BY t.id")
        return self.client.all(sql)

    def pull_budgets(self, store: SnapshotStore) -> tuple | None:
        """Every budget this tenant's subsidiary can see, by month.

        Budget records are subsidiary-scoped; an account-wide budget has no
        subsidiary and is kept for every tenant. With Multi-Book Accounting the
        primary book's budgets are read (and any budget without a book).
        """
        sql = BUDGET_SQL
        if self.subsidiary_id:
            sql += f" AND (b.subsidiary IS NULL OR b.subsidiary = {self.subsidiary_id})"
        book = self.primary_book()
        if book:
            sql += f" AND (b.accountingbook IS NULL OR b.accountingbook = {book})"
        sql += " ORDER BY b.id, p.startdate, bm.period"
        try:
            records = self.client.all(sql)
        except NetSuiteError as exc:
            if exc.status not in (400, 403):
                raise
            self._note(f"budgets could not be read ({exc}); the role needs Transactions - Set Up Budgets")
            return None
        return store.write(self.tenant_id, "budget", to_table("budget", budget_rows(records, self.tenant_id)), {})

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
        for summary, detail, tran_type, label in AGING:
            items = open_items(self.open_documents(tran_type), as_of)
            for name, rows in ((summary, aging_summary_cells(items, self.tenant_id, summary,
                                                             report_key(summary, report_date=as_of.isoformat()),
                                                             as_of, settings.home_currency)),
                               (detail, aging_detail_cells(items, label, self.tenant_id, detail,
                                                           report_key(detail, report_date=as_of.isoformat()),
                                                           as_of, settings.home_currency))):
                key = report_key(name, report_date=as_of.isoformat())
                results[name] = store.write(self.tenant_id, "report_cells", to_table("report_cells", rows),
                                            {"report": name, "report_date": as_of.isoformat()}, partition=key)
        return results

    # -- the Connector interface --------------------------------------------------------

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        settings = self.company_settings()
        today = min(end, date.today())
        master = self.pull_master_data(store)
        ledger = self.pull_general_ledger(store, start, end, basis, full_history=True)
        return {
            "settings": settings,
            "master_data": master,
            "budget": self.pull_budgets(store),
            "documents": pull_documents(self.client, store, self.tenant_id, self.subsidiary_id, start, end),
            "general_ledger": ledger,
            "reports": self.pull_reports(store, start, end, basis, today),
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str]:
        if not store.current(self.tenant_id, "general_ledger"):
            raise FullSyncRequired("no NetSuite ledger stored yet")
        if since.tzinfo is not None:
            since = since.astimezone(timezone.utc).replace(tzinfo=None)
        if now.tzinfo is not None:
            now = now.astimezone(timezone.utc).replace(tzinfo=None)
        after = since - timedelta(days=1)
        join = (", transactionline tl WHERE tl.transaction = t.id AND tl.subsidiary = "
                f"{self.subsidiary_id} AND" if self.subsidiary_id else " WHERE")
        sql = ("SELECT DISTINCT t.id AS tran_id, TO_CHAR(t.trandate, 'YYYY-MM-DD') AS trandate, t.posting AS posting"  # nosec B608 - subsidiary_id is a number checked by _id(); the date is formatted from a datetime
               f" FROM transaction t{join} t.lastmodifieddate >= "
               f"TO_DATE('{after:%Y-%m-%d %H:%M:%S}', 'YYYY-MM-DD HH24:MI:SS') ORDER BY t.id")
        try:
            changed = self.client.all(sql)
        except SuiteQLTooManyResults:
            raise FullSyncRequired("more NetSuite transactions changed than one query returns") from None
        months = {str(r["trandate"])[:7] for r in changed if flag(r.get("posting")) and r.get("trandate")}
        months |= ledger_months(store, self.tenant_id, (str(r["tran_id"]) for r in changed))
        # Deleted transactions leave no trace in lastmodifieddate: compare month totals.
        remote = self.month_totals(now.date())
        local = {r["ym"]: (int(r["n"]), r["gross"]) for r in store.sql(
            self.tenant_id, "SELECT strftime(transaction_date, '%Y-%m') AS ym, count(*) AS n, "
                            "sum(abs(amount)) AS gross FROM general_ledger WHERE source_system = 'netsuite' "
                            "GROUP BY 1").to_pylist()}
        months |= {m for m in set(remote) | set(local) if remote.get(m) != local.get(m)}
        return {m for m in months if m <= f"{now:%Y-%m}"}

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        _check_basis(basis)
        months = sorted(set(months))
        ledger = self._pull_months(store, months, end, basis) if months else {}
        first = date(int(months[0][:4]), int(months[0][5:7]), 1) if months else end
        if months:
            year, month = int(months[-1][:4]), int(months[-1][5:7])
            last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        else:
            last = end
        return {
            "settings": self.company_settings(),
            "master_data": self.pull_master_data(store),
            "budget": self.pull_budgets(store),
            "documents": pull_documents(self.client, store, self.tenant_id, self.subsidiary_id, first,
                                         min(last, end)),
            "general_ledger": ledger,
            "reports": self.pull_reports(store, history_start, end, basis, today),
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }
