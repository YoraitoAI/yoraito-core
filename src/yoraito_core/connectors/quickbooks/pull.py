"""Pulls from QuickBooks into snapshot storage."""

from __future__ import annotations

from datetime import date

from ...ledger import to_table
from ...storage import SnapshotInfo, SnapshotStore
from .client import QboClient
from .reports import trial_balance_rows


def tenant_id_for(realm_id: str) -> str:
    return f"qbo-{realm_id}"


def accounts_by_id(client: QboClient) -> dict[str, dict]:
    # A plain query returns active accounts only; a past trial balance can
    # still carry an account that was made inactive later.
    return {a["Id"]: a for a in client.query_all("Account", where="Active IN (true, false)")}


def fiscal_year_start(as_of: date, start_month: int) -> date:
    """First day of the fiscal year containing ``as_of`` (CompanyInfo.FiscalYearStartMonth)."""
    if not 1 <= start_month <= 12:
        raise ValueError("start_month must be 1-12")
    year = as_of.year if as_of.month >= start_month else as_of.year - 1
    return date(year, start_month, 1)


def pull_trial_balance(client: QboClient, store: SnapshotStore, as_of: date,
                       accounting_method: str = "Accrual",
                       fiscal_year_start_month: int = 1) -> tuple[SnapshotInfo, bool]:
    """Trial balance as of ``as_of``: balance sheet accounts cumulative,
    income and expense accounts for the fiscal year to date."""
    if accounting_method not in ("Accrual", "Cash"):
        raise ValueError("accounting_method must be Accrual or Cash")
    tenant_id = tenant_id_for(client.realm_id)
    report = client.report(
        "TrialBalance",
        start_date=fiscal_year_start(as_of, fiscal_year_start_month).isoformat(),
        end_date=as_of.isoformat(),
        accounting_method=accounting_method,
    )
    rows = trial_balance_rows(report, tenant_id, accounts_by_id(client), as_of)
    params = {"as_of": as_of.isoformat(), "accounting_method": accounting_method, "realm_id": client.realm_id}
    return store.write(tenant_id, "trial_balance", to_table("trial_balance", rows), params)
