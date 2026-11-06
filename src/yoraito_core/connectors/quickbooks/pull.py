"""Pulls from QuickBooks into snapshot storage.

* ``pull_master_data``: every name list, one partition per list.
* ``pull_budgets``: budget lines.
* ``pull_general_ledger``: every posting line, one partition per month, from
  QuickBooks' own GeneralLedger report. Reading the report rather than
  rebuilding postings from invoices, bills and the rest keeps what QuickBooks
  computes itself (inventory cost, sales tax, exchange gains and losses)
  exactly as QuickBooks booked it.
* ``pull_reports``: P&L, balance sheet and cash flow by month, AR and AP aging.
* ``pull_trial_balance``: as before.
* ``pull_all``: all of the above for a date range.

Change data capture tells the sync loop which months to pull again; that loop
lives in yoraito-sync.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from ...ledger import to_table
from ...storage import SnapshotInfo, SnapshotStore
from .client import QboClient, QboError
from .masterdata import MASTER_ENTITIES, budget_rows, master_data_rows, month_number
from .reports import (
    check_balance_sheet,
    general_ledger_columns,
    general_ledger_rows,
    report_cell_rows,
    trial_balance_rows,
)

log = logging.getLogger(__name__)

BASES = ("Accrual", "Cash")


def tenant_id_for(realm_id: str) -> str:
    return f"qbo-{realm_id}"


@dataclass(frozen=True)
class CompanySettings:
    name: str
    home_currency: str
    multicurrency: bool
    class_tracking: bool
    location_tracking: bool
    fiscal_year_start_month: int


def company_settings(client: QboClient) -> CompanySettings:
    info = client.company_info()
    prefs = client.preferences()
    accounting = prefs.get("AccountingInfoPrefs") or {}
    currency = prefs.get("CurrencyPrefs") or {}
    return CompanySettings(
        name=info.get("CompanyName") or info.get("LegalName") or client.realm_id,
        home_currency=(currency.get("HomeCurrency") or {}).get("value") or info.get("Country") or "",
        multicurrency=bool(currency.get("MultiCurrencyEnabled")),
        class_tracking=bool(accounting.get("ClassTrackingPerTxn") or accounting.get("ClassTrackingPerTxnLine")),
        location_tracking=bool(accounting.get("TrackDepartments")),
        fiscal_year_start_month=month_number(info.get("FiscalYearStartMonth")
                                             or accounting.get("FirstMonthOfFiscalYear")),
    )


def accounts_by_id(client: QboClient) -> dict[str, dict]:
    # A plain query returns active accounts only; a past period can still
    # carry an account that was made inactive later.
    return {a["Id"]: a for a in client.query_all("Account", where="Active IN (true, false)")}


def fiscal_year_start(as_of: date, start_month: int) -> date:
    """First day of the fiscal year containing ``as_of`` (CompanyInfo.FiscalYearStartMonth)."""
    if not 1 <= start_month <= 12:
        raise ValueError("start_month must be 1-12")
    year = as_of.year if as_of.month >= start_month else as_of.year - 1
    return date(year, start_month, 1)


def months(start: date, end: date) -> list[tuple[date, date]]:
    """Calendar months covering ``start``..``end``, clipped to that range."""
    if end < start:
        raise ValueError("end before start")
    out = []
    cursor = start
    while cursor <= end:
        next_month = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
        out.append((cursor, min(end, next_month - timedelta(days=1))))
        cursor = next_month
    return out


def _check_basis(basis: str) -> None:
    if basis not in BASES:
        raise ValueError("accounting_method must be Accrual or Cash")


# -- master data and budgets ----------------------------------------------------------


def pull_master_data(client: QboClient, store: SnapshotStore) -> dict[str, tuple[SnapshotInfo, bool]]:
    tenant_id = tenant_id_for(client.realm_id)
    results = {}
    for entity, include_inactive in MASTER_ENTITIES:
        records = list(client.query_all(entity, where="Active IN (true, false)" if include_inactive else None))
        rows = master_data_rows(entity, records, tenant_id)
        results[entity] = store.write(tenant_id, "master_data", to_table("master_data", rows),
                                      {"entity": entity, "include_inactive": include_inactive}, partition=entity)
    info_rows = master_data_rows("CompanyInfo", [client.company_info()], tenant_id)
    results["CompanyInfo"] = store.write(tenant_id, "master_data", to_table("master_data", info_rows),
                                         {"entity": "CompanyInfo"}, partition="CompanyInfo")
    return results


def pull_budgets(client: QboClient, store: SnapshotStore) -> tuple[SnapshotInfo, bool]:
    tenant_id = tenant_id_for(client.realm_id)
    budgets = list(client.query_all("Budget", where="Active IN (true, false)"))
    return store.write(tenant_id, "budget", to_table("budget", budget_rows(budgets, tenant_id)), {})


# -- general ledger -------------------------------------------------------------------


def _oversized(error: QboError) -> bool:
    message = str(error).lower()
    return error.status >= 500 or any(w in message for w in ("too large", "exceed", "timed out", "timeout"))


def _ledger_range(client: QboClient, start: date, end: date, basis: str, columns: list[str],
                  tenant_id: str, entity_name: str, accounts: dict[str, dict]) -> list[dict]:
    try:
        report = client.report(
            "GeneralLedger",
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            accounting_method=basis,
            columns=",".join(columns),
        )
    except QboError as error:
        # A month can be too big for one report response; halve it.
        if start < end and _oversized(error):
            middle = start + (end - start) // 2
            log.info("GeneralLedger %s..%s too large, splitting", start, end)
            return (_ledger_range(client, start, middle, basis, columns, tenant_id, entity_name, accounts)
                    + _ledger_range(client, middle + timedelta(days=1), end, basis, columns, tenant_id,
                                    entity_name, accounts))
        raise
    return general_ledger_rows(report, tenant_id, entity_name, accounts, columns)


def pull_general_ledger(client: QboClient, store: SnapshotStore, start: date, end: date,
                        basis: str = "Accrual", settings: CompanySettings | None = None,
                        accounts: dict[str, dict] | None = None,
                        on_month: Callable[[str, SnapshotInfo, bool], None] | None = None,
                        ) -> dict[str, tuple[SnapshotInfo, bool]]:
    """Pull every posting line in the months ``start`` to ``end`` fall in, one
    partition per month.

    Whole calendar months are always pulled, so a partition never holds part
    of a month and a later pull of the same month replaces it completely. Rows
    are checked to balance per report before anything is stored.
    """
    _check_basis(basis)
    settings = settings or company_settings(client)
    accounts = accounts if accounts is not None else accounts_by_id(client)
    tenant_id = tenant_id_for(client.realm_id)
    columns = general_ledger_columns(settings.multicurrency, settings.class_tracking, settings.location_tracking)
    first = start.replace(day=1)
    last = date(end.year + end.month // 12, end.month % 12 + 1, 1) - timedelta(days=1)
    results = {}
    for month_start, month_end in months(first, last):
        rows = _ledger_range(client, month_start, month_end, basis, columns, tenant_id, settings.name, accounts)
        partition = f"{basis}.{month_start:%Y-%m}"
        params = {"start_date": month_start.isoformat(), "end_date": month_end.isoformat(),
                  "accounting_method": basis, "columns": columns}
        result = store.write(tenant_id, "general_ledger", to_table("general_ledger", rows), params,
                             partition=partition)
        results[partition] = result
        if on_month:
            on_month(partition, *result)
    return results


# -- reports ---------------------------------------------------------------------------

_KEY_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


def report_key(name: str, **params: str) -> str:
    parts = [name] + [f"{k}-{v}" for k, v in sorted(params.items()) if v]
    return _KEY_CHARS.sub("_", ".".join(parts))[:128]


def pull_report(client: QboClient, store: SnapshotStore, name: str, check: Callable[[dict], None] | None = None,
                **params: str) -> tuple[SnapshotInfo, bool]:
    tenant_id = tenant_id_for(client.realm_id)
    report = client.report(name, **params)
    if check:
        check(report)
    key = report_key(name, **params)
    rows = report_cell_rows(report, tenant_id, key, params.get("accounting_method"))
    return store.write(tenant_id, "report_cells", to_table("report_cells", rows), {"report": name, **params},
                       partition=key)


def pull_reports(client: QboClient, store: SnapshotStore, start: date, end: date,
                 basis: str = "Accrual") -> dict[str, tuple[SnapshotInfo, bool]]:
    """P&L, balance sheet and cash flow by month for ``start``..``end``; AR and
    AP aging (summary and detail) as of ``end``."""
    _check_basis(basis)
    period = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    monthly = {**period, "summarize_column_by": "Month"}
    as_of = {"report_date": end.isoformat()}
    plan = [
        ("ProfitAndLoss", {**monthly, "accounting_method": basis}, None),
        ("BalanceSheet", {**monthly, "accounting_method": basis}, check_balance_sheet),
        ("CashFlow", monthly, None),
        ("AgedReceivables", as_of, None),
        ("AgedReceivableDetail", as_of, None),
        ("AgedPayables", as_of, None),
        ("AgedPayableDetail", as_of, None),
    ]
    return {name: pull_report(client, store, name, check, **params) for name, params, check in plan}


def pull_trial_balance(client: QboClient, store: SnapshotStore, as_of: date,
                       accounting_method: str = "Accrual",
                       fiscal_year_start_month: int = 1,
                       accounts: dict[str, dict] | None = None) -> tuple[SnapshotInfo, bool]:
    """Trial balance as of ``as_of``: balance sheet accounts cumulative,
    income and expense accounts for the fiscal year to date."""
    _check_basis(accounting_method)
    tenant_id = tenant_id_for(client.realm_id)
    report = client.report(
        "TrialBalance",
        start_date=fiscal_year_start(as_of, fiscal_year_start_month).isoformat(),
        end_date=as_of.isoformat(),
        accounting_method=accounting_method,
    )
    accounts = accounts if accounts is not None else accounts_by_id(client)
    rows = trial_balance_rows(report, tenant_id, accounts, as_of)
    params = {"as_of": as_of.isoformat(), "accounting_method": accounting_method, "realm_id": client.realm_id}
    return store.write(tenant_id, "trial_balance", to_table("trial_balance", rows), params)


# -- everything -------------------------------------------------------------------------


def pull_all(client: QboClient, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
    """Master data, budgets, the general ledger by month, the standard reports
    and the trial balance at ``end``. Returns what was written."""
    _check_basis(basis)
    settings = company_settings(client)
    master = pull_master_data(client, store)
    tenant_id = tenant_id_for(client.realm_id)
    _, account_table = store.read(tenant_id, "master_data", partition="Account")
    accounts = {r["entity_id"]: json.loads(r["record_json"]) for r in account_table.to_pylist()}
    return {
        "settings": settings,
        "master_data": master,
        "budget": pull_budgets(client, store),
        "general_ledger": pull_general_ledger(client, store, start, end, basis, settings, accounts),
        "reports": pull_reports(client, store, start, end, basis),
        "trial_balance": pull_trial_balance(client, store, end, basis, settings.fiscal_year_start_month, accounts),
    }
