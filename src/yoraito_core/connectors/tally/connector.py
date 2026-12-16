"""TallyPrime as a :class:`~yoraito_core.connectors.base.Connector`.

TallyPrime runs on the user's own Windows PC and answers XML over HTTP (see
:mod:`.client`). There is no login: the connection settings are the host, the
port and the company's name. What is pulled:

* settings and master data: the open company (name, GUID, books beginning,
  financial year beginning, base currency symbol), groups, ledgers (with
  parent group, opening balance and GSTIN), voucher types, stock items; party
  ledgers (Sundry Debtors and Sundry Creditors, at any depth) become contacts;
* the general ledger from the company's vouchers, one month per request (see
  :meth:`.client.TallyClient.vouchers`), one row per ledger entry of every
  voucher that posts to the books;
* the trial balance, P&L by month and balance sheet by month, computed from
  the opening balances and the stored ledger (:mod:`.reports`). Stock is at
  the values TallyPrime gives its stock items: each month's change is a
  "Stock Valuation" entry in the ledger. The closing balances Tally
  reports for balance-sheet ledgers are compared with the computed ones and
  differences are noted;
* AR and AP aging from the party ledgers' balances (see :mod:`.reports` for why
  not from bills).

The tenant id is ``tally-<company GUID>``. Tally gives every company a GUID
(its masters' GUIDs start with it), which survives renaming the company and
moving its data folder; if Tally sends none, a slug of the company name is used
instead, which changes if the company is renamed.

Tally has no change tracking, so ``changed_months`` returns ``None`` and the
sync loop re-pulls recent months. Vouchers post on their dates; only the
accrual basis is available.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET  # nosec B405 - Tally responses are parsed only in tally/client.py, which refuses any DOCTYPE or ENTITY declaration first
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from ...ledger import to_table
from ...storage import SnapshotStore
from ..base import CompanySettings
from ..quickbooks.pull import report_key
from .client import TallyClient, TallyCompanyNotOpen, TallyResponseError
from .documents import pull_documents
from .masters import (
    ZERO,
    Account,
    Chart,
    VoucherTypes,
    company_key,
    currency_code,
    debit_positive,
    group_from,
    name_of,
    norm,
    parse_date,
    text,
)
from .reports import (
    aging_detail_cells,
    aging_summary_cells,
    balance_sheet_cells,
    closing_balance_mismatches,
    month_end,
    month_starts,
    open_items,
    opening_date,
    opening_postings,
    profit_and_loss_cells,
    stock_accounts,
    stock_ledger_rows,
    trial_balance_rows,
)
from .vouchers import VoucherStats, ledger_rows

GROUP_METHODS = ("Name", "Parent", "GUID", "IsRevenue", "IsDeemedPositive", "AffectsGrossProfit")
LEDGER_METHODS = ("Name", "Parent", "GUID", "MasterID", "OpeningBalance", "ClosingBalance", "PartyGSTIN")
VOUCHER_TYPE_METHODS = ("Name", "Parent", "GUID")
STOCK_ITEM_METHODS = ("Name", "Parent", "GUID", "BaseUnits")
STOCK_VALUE_METHODS = ("Name", "OpeningValue", "ClosingValue")
DEFAULT_FISCAL_START_MONTH = 4  # April, the Indian financial year


def tenant_id_for(company_id: str) -> str:
    return f"tally-{company_id}"


@dataclass(frozen=True)
class TallyCompanySettings(CompanySettings):
    books_from: date | None = None            # Tally's "Books beginning from"
    financial_year_from: date | None = None   # Tally's "Financial year beginning from"
    company_guid: str | None = None


def _check_basis(basis: str) -> None:
    if basis != "Accrual":
        raise ValueError("Tally's vouchers post on the accrual basis; cash basis is not available")


def _month(value: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}", value or ""):
        raise ValueError(f"not a month (YYYY-MM): {value!r}")
    return date(int(value[:4]), int(value[5:7]), 1)


class TallyConnector:
    provider = "tally"

    def __init__(self, client: TallyClient, company_id: str | None = None, currency: str | None = None) -> None:
        """``company_id``: the id from an earlier connection (saves asking Tally);
        ``currency``: ISO code of the base currency, if Tally's symbol is not one."""
        self.client = client
        self._company_id = company_id
        self._currency = currency.upper() if currency else None
        self._company: dict | None = None
        self._settings: TallyCompanySettings | None = None
        self._groups: list | None = None
        self._ledgers: dict[date, list[ET.Element]] = {}
        self._types: VoucherTypes | None = None
        self._stock_items: bool | None = None       # value stock from stock items?
        self._stock: dict[date, Decimal] = {}       # stock at the end of a day, debit-positive
        self._stock_failed = False
        self.notes: list[str] = []

    def _note(self, note: str) -> None:
        if note not in self.notes:
            self.notes.append(note)

    @property
    def account_id(self) -> str:
        if self._company_id is None:
            company = self.company()
            self._company_id = company_key(company["name"], company["guid"])
            if not company["guid"]:
                self._note("Tally sent no company GUID; the tenant id is a slug of the company name and changes if "
                           "the company is renamed")
        return self._company_id

    @property
    def tenant_id(self) -> str:
        return tenant_id_for(self.account_id)

    # -- company and settings -----------------------------------------------------------

    def company(self) -> dict:
        """The configured company among those open in TallyPrime."""
        if self._company is None:
            open_companies = [(name_of(e), e) for e in self.client.companies()]
            if not open_companies:
                raise TallyCompanyNotOpen("No company is open in TallyPrime. Open one with Company > Select.")
            match = next((e for name, e in open_companies if norm(name) == norm(self.client.company)), None)
            if match is None:
                names = ", ".join(sorted(name for name, _ in open_companies))
                raise TallyCompanyNotOpen(f"{self.client.company!r} is not open in TallyPrime (open: {names}). "
                                          "Open it with Company > Select, or check the company name.")
            self.client.company = name_of(match)  # select it by the exact name Tally uses
            self._company = {
                "name": name_of(match), "guid": text(match, "GUID") or None,
                "books_from": parse_date(text(match, "BOOKSFROM")),
                "starting_from": parse_date(text(match, "STARTINGFROM")),
                "currency_symbol": text(match, "CURRENCYNAME") or None,
            }
        return self._company

    def company_settings(self) -> TallyCompanySettings:
        if self._settings is None:
            company = self.company()
            code = self._currency or currency_code(company["currency_symbol"])
            if code is None:
                code = "INR"
                self._note(f"Tally's base currency symbol {company['currency_symbol']!r} is not an ISO code; INR was "
                           "assumed. Pass currency= to the connector to set it.")
            year_from = company["starting_from"]
            if year_from is None:
                self._note("Tally sent no financial year beginning; April was assumed")
            try:
                currencies = self.client.collection("Currency", ("Name",))
                multicurrency = len(currencies) > 1
            except TallyResponseError as exc:
                multicurrency = False
                self._note(f"Could not list Tally's currencies ({exc}); multicurrency taken as off")
            self._settings = TallyCompanySettings(
                name=company["name"], home_currency=code, multicurrency=multicurrency, class_tracking=False,
                location_tracking=False,
                fiscal_year_start_month=year_from.month if year_from else DEFAULT_FISCAL_START_MONTH,
                books_from=company["books_from"], financial_year_from=year_from, company_guid=company["guid"],
            )
        return self._settings

    # -- masters --------------------------------------------------------------------------

    def groups(self) -> list:
        if self._groups is None:
            self._groups = [group_from(e) for e in self.client.collection("Group", GROUP_METHODS)]
        return self._groups

    def ledgers(self, as_of: date) -> list[ET.Element]:
        """Ledger masters; opening balances at the books' beginning, closing balances at ``as_of``."""
        if as_of not in self._ledgers:
            settings = self.company_settings()
            start = settings.books_from if settings.books_from and settings.books_from <= as_of else None
            self._ledgers[as_of] = self.client.collection("Ledger", LEDGER_METHODS, from_date=start, to_date=as_of)
        return self._ledgers[as_of]

    def chart(self, as_of: date | None = None) -> Chart:
        if as_of is None:
            as_of = next(iter(self._ledgers), None) or date.today()
        chart = Chart(self.groups(), self.ledgers(as_of))
        unplaced = sorted(a.name for a in chart.accounts.values() if a.classification is None)
        if unplaced:
            self._note("Ledgers whose group could not be traced to a Tally primary group (left unclassified): "
                       + ", ".join(unplaced[:10]))
        if chart.cycles:
            self._note("Tally's group list has a loop at: " + ", ".join(sorted(chart.cycles)))
        return chart

    def voucher_types(self) -> VoucherTypes:
        if self._types is None:
            self._types = VoucherTypes(self.client.collection("VoucherType", VOUCHER_TYPE_METHODS))
        return self._types

    def _master_row(self, entity: str, record: dict, entity_id: str, name: str | None, parent: str | None = None,
                    active: bool | None = True) -> dict:
        return {
            "tenant_id": self.tenant_id, "source_system": "tally", "entity_type": entity, "entity_id": entity_id,
            "name": name, "fully_qualified_name": None, "code": None, "active": active, "parent_id": parent or None,
            "updated_at": None, "record_json": json.dumps(record, sort_keys=True, default=str),
            "source_ref": f"tally:{entity}/{entity_id}",
        }

    def pull_master_data(self, store: SnapshotStore, as_of: date | None = None) -> dict:
        settings = self.company_settings()
        chart = self.chart(as_of or date.today())
        groups = {norm(g.name): g for g in self.groups()}

        def group_id(name: str) -> str | None:
            group = groups.get(norm(name))
            return (group.guid or group.name) if group else None

        def account_record(a: Account) -> dict:
            return {**a.record, "primary_group": a.primary, "predefined_group": a.nearest,
                    "classification": a.classification, "opening_balance_debit": str(a.opening)}

        lists = {
            "Company": [self._master_row("Company", {**self.company(), "fiscal_year_start_month":
                                                     settings.fiscal_year_start_month,
                                                     "home_currency": settings.home_currency},
                                         self.account_id, settings.name)],
            "Group": [self._master_row("Group", {"name": g.name, "parent": g.parent, "reserved_name": g.reserved or None,
                                                 "guid": g.guid or None, "classification": chart.place(g.name)[
                                                     "classification"]},
                                       g.guid or g.name, g.name, group_id(g.parent)) for g in self.groups()],
            "Account": [self._master_row("Account", account_record(a), a.id, a.name, group_id(a.parent))
                        for a in chart.accounts.values()],
            "Contact": [self._master_row("Contact", {**account_record(a), "contact_type": a.party}, a.id, a.name,
                                         group_id(a.parent)) for a in chart.parties()],
            "VoucherType": [self._master_row("VoucherType", {"name": name, "parent": parent, "reserved_name":
                                                             reserved or None, "base_type": self.voucher_types().base(name)},
                                             name, name, parent if norm(parent) != norm(name) else None)
                            for name, parent, reserved in self.voucher_types().types.values()],
        }
        try:
            items = self.client.collection("StockItem", STOCK_ITEM_METHODS)
            lists["Item"] = [self._master_row("Item", {"name": name_of(e), "parent": text(e, "PARENT"),
                                                       "base_units": text(e, "BASEUNITS"), "guid": text(e, "GUID")},
                                              text(e, "GUID") or name_of(e), name_of(e), text(e, "PARENT"))
                             for e in items if name_of(e)]
        except TallyResponseError as exc:
            self._note(f"Stock items were not pulled ({exc})")
        return {entity: store.write(self.tenant_id, "master_data", to_table("master_data", rows),
                                    {"entity": entity}, partition=entity)
                for entity, rows in lists.items()}

    # -- general ledger -----------------------------------------------------------------------

    def _pull_months(self, store: SnapshotStore, months: list[date], end: date, basis: str,
                     today: date | None = None) -> dict:
        """Each month's vouchers, and its change in stock up to its last day or ``today``
        (default: the date), whichever is first."""
        today = today or date.today()
        settings = self.company_settings()
        chart = self.chart()
        types = self.voucher_types()
        stats = VoucherStats()
        results = {}
        for first in months:
            last = min(month_end(first), end)
            if first > last:
                continue
            vouchers = self.client.vouchers(first, last, settings.books_from)
            rows = ledger_rows(vouchers, chart, types, self.tenant_id, settings.name, settings.home_currency,
                               first, last, stats)
            pull_documents(store, self.tenant_id, vouchers, chart, types, first, last)
            rows += self._stock_rows(first, min(last, today))
            partition = f"{basis}.{first:%Y-%m}"
            results[partition] = store.write(
                self.tenant_id, "general_ledger", to_table("general_ledger", rows),
                {"start_date": first.isoformat(), "end_date": month_end(first).isoformat(),
                 "accounting_method": basis}, partition=partition)
        for note in stats.notes():
            self._note(note)
        return results

    def pull_general_ledger(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                            full_history: bool = False, today: date | None = None) -> dict:
        """Ledger months ``start``..``end``, one voucher request a month. With
        ``full_history``, every month from the books' beginning is pulled."""
        _check_basis(basis)
        first = start
        books_from = self.company_settings().books_from
        if full_history and books_from and books_from < start:
            first = books_from
        return self._pull_months(store, month_starts(first, end), end, basis, today)

    # -- stock --------------------------------------------------------------------------------

    def _values_stock_items(self) -> bool:
        """Whether stock comes from stock items: the company has some, and no ledger
        under Stock-in-Hand (which is where a company not integrated with
        inventory keeps its closing stock)."""
        if self._stock_items is None:
            if any(a.is_stock for a in self.chart().accounts.values()):
                self._stock_items = False
                self._note("Stock-in-Hand has ledgers, so stock is what was posted to them; stock items were not "
                           "valued")
            else:
                try:
                    self._stock_items = bool(self.client.collection("StockItem", ("Name",)))
                except TallyResponseError as exc:
                    self._stock_items = False
                    self._note(f"Stock items could not be listed ({exc}); stock was not valued")
        return self._stock_items

    def _stock_total(self, from_date: date, to_date: date, tag: str) -> Decimal:
        items = self.client.collection("StockItem", STOCK_VALUE_METHODS, from_date=from_date, to_date=to_date)
        return sum((debit_positive(text(e, tag)) for e in items), ZERO)

    def stock_value(self, day: date) -> Decimal:
        """All stock at the end of ``day`` as TallyPrime values it, debit-positive.
        A month end is read as the opening value of the next month, because
        Educational mode ignores a period ending on the 30th (see the client's
        docstring); another day is the closing value of a period ending that day."""
        if day not in self._stock:
            following = day + timedelta(days=1)
            if following.day == 1:
                self._stock[day] = self._stock_total(following, following, "OPENINGVALUE")
            else:
                self._stock[day] = self._stock_total(day.replace(day=1), day, "CLOSINGVALUE")
        return self._stock[day]

    def stock_opening(self) -> Decimal:
        """The stock at the books' beginning (zero when stock is not valued from stock items)."""
        books_from = self.company_settings().books_from
        if books_from is None or not self._values_stock_items():
            return ZERO
        day = books_from - timedelta(days=1)
        if day not in self._stock:
            self._stock[day] = self._stock_total(books_from, books_from, "OPENINGVALUE")
        return self._stock[day]

    def _stock_rows(self, first: date, last: date) -> list[dict]:
        """The change in stock from the day before ``first`` to ``last`` as ledger rows dated
        ``last`` (see :func:`.reports.stock_ledger_rows`). For the current month ``last`` is
        today, so a trial balance as of today has it."""
        books_from = self.company_settings().books_from
        if last < first or books_from is None or self._stock_failed or not self._values_stock_items():
            return []
        settings = self.company_settings()
        try:
            before = self.stock_opening() if first <= books_from else self.stock_value(first - timedelta(days=1))
            change = self.stock_value(last) - before
        except TallyResponseError as exc:
            self._stock_failed = True
            self._note(f"Stock values could not be read ({exc}); the ledger and reports have no stock")
            return []
        self._note("Stock is valued as TallyPrime values its stock items: each month's change is a Stock "
                   "Valuation entry in the ledger, to Closing Stock (Current Assets) against Change in Stock "
                   "(cost of goods sold)")
        return stock_ledger_rows(self.tenant_id, settings.name, settings.home_currency, last, change, first)

    # -- balances and reports -----------------------------------------------------------------

    def _ledger_entries(self, store: SnapshotStore) -> list[dict]:
        if not store.current(self.tenant_id, "general_ledger"):
            return []
        table = store.sql(self.tenant_id, "SELECT account_id, transaction_date, debit - credit AS net, "
                                          "transaction_type, doc_number, transaction_id FROM general_ledger "
                                          "WHERE source_system = 'tally'")
        return table.to_pylist()

    def _books(self, store: SnapshotStore, as_of: date) -> tuple[dict[str, Account], list, list[dict]]:
        """Accounts, postings (openings with the opening stock, and the ledger) and the raw ledger entries."""
        accounts = dict(self.chart(as_of).accounts)
        try:
            stock_opening = ZERO if self._stock_failed else self.stock_opening()
        except TallyResponseError as exc:
            self._stock_failed, stock_opening = True, ZERO
            self._note(f"Stock values could not be read ({exc}); the ledger and reports have no stock")
        if self._stock_items:
            accounts.update(stock_accounts())
        postings, difference = opening_postings(accounts, self.company_settings().books_from, stock_opening)
        if difference is not None:
            accounts[difference.id] = difference
            self._note("Tally's opening balances (with the opening stock) do not net to zero; the difference is "
                       "shown as 'Difference in opening balances'")
        entries = self._ledger_entries(store)
        postings += [(e["account_id"], e["transaction_date"], e["net"]) for e in entries]
        return accounts, postings, entries

    def pull_trial_balance(self, store: SnapshotStore, as_of: date, basis: str = "Accrual") -> tuple:
        """Computed from the opening balances and the stored ledger, so pull the ledger first."""
        _check_basis(basis)
        settings = self.company_settings()
        accounts, postings, _ = self._books(store, as_of)
        rows = trial_balance_rows(postings, accounts, self.tenant_id, as_of, settings.fiscal_year_start_month,
                                  settings.home_currency)
        mismatches = closing_balance_mismatches(postings, accounts, as_of, settings.fiscal_year_start_month)
        if mismatches:
            self._note(f"Closing balances Tally reports for {as_of.isoformat()} differ from the computed ones for "
                       f"{len(mismatches)} ledgers: " + "; ".join(mismatches[:5]))
        return store.write(self.tenant_id, "trial_balance", to_table("trial_balance", rows),
                           {"as_of": as_of.isoformat(), "accounting_method": basis,
                            "computed_from": "opening_balances+general_ledger"})

    def pull_reports(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual",
                     today: date | None = None) -> dict:
        """P&L and balance sheet by month, AR and AP aging as of ``today``."""
        _check_basis(basis)
        settings = self.company_settings()
        as_of = today or date.today()
        accounts, postings, entries = self._books(store, as_of)
        params = {"start_date": start.isoformat(), "end_date": end.isoformat(), "summarize_column_by": "Month",
                  "accounting_method": basis}
        results = {}
        key = report_key("ProfitAndLoss", **params)
        results["ProfitAndLoss"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", profit_and_loss_cells(postings, accounts, self.tenant_id, key, start, end, basis,
                                                           settings.home_currency)),
            {"report": "ProfitAndLoss", **params}, partition=key)
        key = report_key("BalanceSheet", **params)
        results["BalanceSheet"] = store.write(
            self.tenant_id, "report_cells",
            to_table("report_cells", balance_sheet_cells(postings, accounts, self.tenant_id, key, start, end,
                                                         settings.fiscal_year_start_month, basis,
                                                         settings.home_currency)),
            {"report": "BalanceSheet", **params}, partition=key)

        by_account: dict[str, list[dict]] = {}
        for e in entries:
            by_account.setdefault(e["account_id"], []).append(
                {"date": e["transaction_date"], "net": e["net"], "type": e["transaction_type"],
                 "number": e["doc_number"], "id": e["transaction_id"]})
        opening_day = opening_date(settings.books_from)
        receivable, payable = [], []
        for account in accounts.values():
            if not account.party:
                continue
            party_entries = list(by_account.get(account.id, []))
            if account.opening:
                party_entries.append({"date": opening_day, "net": account.opening,
                                      "type": "Opening Balance", "number": None, "id": f"opening:{account.id}"})
            items = open_items(account, party_entries, as_of, receivable=account.party == "Customer")
            (receivable if account.party == "Customer" else payable).extend(items)
        self._note("Aging is from Sundry Debtors' and Sundry Creditors' ledger balances, matched first in first out "
                   "to their latest postings and aged by posting date; Tally's bill-wise details were not used")
        plan = (("AgedReceivables", aging_summary_cells, receivable),
                ("AgedReceivableDetail", aging_detail_cells, receivable),
                ("AgedPayables", aging_summary_cells, payable),
                ("AgedPayableDetail", aging_detail_cells, payable))
        for name, build, items in plan:
            key = report_key(name, report_date=as_of.isoformat())
            rows = build(items, self.tenant_id, name, key, as_of, settings.home_currency)
            results[name] = store.write(self.tenant_id, "report_cells", to_table("report_cells", rows),
                                        {"report": name, "report_date": as_of.isoformat()}, partition=key)
        return results

    # -- the Connector interface --------------------------------------------------------

    def _fixed_notes(self) -> None:
        self._note("Budgets and cost centres were not pulled")

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        _check_basis(basis)
        settings = self.company_settings()
        today = min(end, date.today())
        master = self.pull_master_data(store, today)
        ledger = self.pull_general_ledger(store, start, end, basis, full_history=True, today=today)
        self._fixed_notes()
        return {
            "settings": settings,
            "master_data": master,
            "general_ledger": ledger,
            "reports": self.pull_reports(store, start, end, basis, today),
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str] | None:
        """Tally keeps no list of changes; the sync loop re-pulls recent months."""
        return None

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        _check_basis(basis)
        settings = self.company_settings()
        master = self.pull_master_data(store, today)
        firsts = sorted({_month(m) for m in months})
        ledger = self._pull_months(store, [m for m in firsts if m <= end], end, basis, today)
        self._fixed_notes()
        return {
            "settings": settings,
            "master_data": master,
            "general_ledger": ledger,
            "reports": self.pull_reports(store, history_start, end, basis, today),
            "trial_balance": self.pull_trial_balance(store, today, basis),
            "notes": list(self.notes),
        }
