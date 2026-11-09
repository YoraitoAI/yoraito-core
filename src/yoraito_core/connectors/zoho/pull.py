"""Pulls from Zoho Books into snapshot storage."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, timedelta

from ...ledger import to_table
from ...storage import SnapshotInfo, SnapshotStore
from .client import ZohoClient
from .reports import trial_balance_rows, report_cell_rows, aging_cells, journal_rows


def tenant_id_for(org_id: str) -> str:
    return f"zoho-{org_id}"


def accounts_by_id(client: ZohoClient) -> dict[str, dict]:
    return {a["account_id"]: a for a in client.all("chartofaccounts", "chartofaccounts")}


def company_settings(client: ZohoClient) -> dict:
    """Read organization settings from Zoho."""
    orgs = client.all("organizations", "organizations")
    org = orgs[0] if orgs else {}
    return {
        "name": org.get("name", ""),
        "home_currency": org.get("currency_code", "USD"),
        "multicurrency": org.get("is_multi_currency_enabled", False),
        "class_tracking": False,
        "location_tracking": False,
        "fiscal_year_start_month": 1,
        "organization_id": org.get("organization_id", client.organization_id),
    }


def pull_master_data(client: ZohoClient, store: SnapshotStore) -> dict:
    """Pull all master data from Zoho Books."""
    tenant_id = tenant_id_for(client.organization_id)
    results = {}

    # Chart of Accounts
    accounts = client.all("chartofaccounts", "chartofaccounts")
    rows = []
    for a in accounts:
        rows.append({
            "tenant_id": tenant_id,
            "source_system": "zoho",
            "entity_type": "Account",
            "entity_id": a.get("account_id", ""),
            "name": a.get("account_name", ""),
            "fully_qualified_name": a.get("account_name", ""),
            "code": a.get("account_code", ""),
            "active": a.get("is_active", True),
            "parent_id": a.get("parent_account_id"),
            "updated_at": None,
            "record_json": json.dumps(a, sort_keys=True),
            "source_ref": f"zoho:Account/{a.get('account_id', '')}",
        })
    results["Account"] = store.write(tenant_id, "master_data", to_table("master_data", rows),
                                     {"entity": "Account"}, partition="Account")

    # Contacts (customers and vendors)
    contacts = client.all("contacts", "contacts")
    rows = []
    for c in contacts:
        rows.append({
            "tenant_id": tenant_id,
            "source_system": "zoho",
            "entity_type": "Contact",
            "entity_id": c.get("contact_id", ""),
            "name": c.get("contact_name", ""),
            "fully_qualified_name": c.get("contact_name", ""),
            "code": None,
            "active": c.get("status", "active") == "active",
            "parent_id": None,
            "updated_at": None,
            "record_json": json.dumps(c, sort_keys=True),
            "source_ref": f"zoho:Contact/{c.get('contact_id', '')}",
        })
    results["Contact"] = store.write(tenant_id, "master_data", to_table("master_data", rows),
                                      {"entity": "Contact"}, partition="Contact")

    # Items
    items = client.all("items", "items")
    rows = []
    for i in items:
        rows.append({
            "tenant_id": tenant_id,
            "source_system": "zoho",
            "entity_type": "Item",
            "entity_id": i.get("item_id", ""),
            "name": i.get("name", ""),
            "fully_qualified_name": i.get("name", ""),
            "code": i.get("sku", ""),
            "active": i.get("status", "active") == "active",
            "parent_id": None,
            "updated_at": None,
            "record_json": json.dumps(i, sort_keys=True),
            "source_ref": f"zoho:Item/{i.get('item_id', '')}",
        })
    results["Item"] = store.write(tenant_id, "master_data", to_table("master_data", rows),
                                   {"entity": "Item"}, partition="Item")

    # Organization
    orgs = client.all("organizations", "organizations")
    if orgs:
        org = orgs[0]
        rows = [{
            "tenant_id": tenant_id,
            "source_system": "zoho",
            "entity_type": "Organization",
            "entity_id": org.get("organization_id", ""),
            "name": org.get("name", ""),
            "fully_qualified_name": org.get("name", ""),
            "code": None,
            "active": True,
            "parent_id": None,
            "updated_at": None,
            "record_json": json.dumps(org, sort_keys=True),
            "source_ref": f"zoho:Organization/{org.get('organization_id', '')}",
        }]
        results["Organization"] = store.write(tenant_id, "master_data", to_table("master_data", rows),
                                              {"entity": "Organization"}, partition="Organization")

    return results


def pull_budgets(client: ZohoClient, store: SnapshotStore) -> dict:
    """Pull budgets from Zoho Books. Zoho has a budgets endpoint."""
    tenant_id = tenant_id_for(client.organization_id)
    try:
        budgets = client.all("budgets", "budgets")
        rows = []
        for b in budgets:
            rows.append({
                "tenant_id": tenant_id,
                "source_system": "zoho",
                "budget_id": b.get("budget_id", ""),
                "budget_name": b.get("budget_name", ""),
                "budget_type": b.get("budget_type", ""),
                "entry_type": b.get("budget_period", "monthly"),
                "active": True,
                "period_date": b.get("start_date", ""),
                "account_id": b.get("account_id", ""),
                "account_name": b.get("account_name", ""),
                "class_id": None,
                "location_id": None,
                "customer_id": None,
                "amount": b.get("budget_amount", 0),
                "source_ref": f"zoho:Budget/{b.get('budget_id', '')}",
            })
        if rows:
            return {"budget": store.write(tenant_id, "budget", to_table("budget", rows), {"entity": "budget"})}
    except Exception:
        pass
    return {}


def pull_reports(client: ZohoClient, store: SnapshotStore, start_date: str, end_date: str,
                 basis: str = "Accrual") -> dict:
    """Pull standard reports from Zoho Books."""
    tenant_id = tenant_id_for(client.organization_id)
    results = {}

    # Trial Balance
    try:
        report = client.report("reports/trialbalance", {"from_date": start_date, "to_date": end_date})
        from datetime import date
        as_of = date.fromisoformat(end_date)
        rows = trial_balance_rows(report, tenant_id, {}, as_of)
        results["TrialBalance"] = store.write(tenant_id, "trial_balance", to_table("trial_balance", rows),
                                              {"start_date": start_date, "end_date": end_date})
    except Exception:
        pass

    # Profit and Loss
    try:
        report = client.report("reports/profitandloss", {"from_date": start_date, "to_date": end_date})
        key = f"ProfitAndLoss:{start_date}:{end_date}"
        rows = report_cell_rows(report, tenant_id, "ProfitAndLoss", {"start_date": start_date, "end_date": end_date}, "USD")
        results["ProfitAndLoss"] = store.write(tenant_id, "report_cells", to_table("report_cells", rows),
                                               {"report": "ProfitAndLoss", "start_date": start_date, "end_date": end_date},
                                               partition=key)
    except Exception:
        pass

    # Balance Sheet
    try:
        report = client.report("reports/balancesheet", {"from_date": start_date, "to_date": end_date})
        key = f"BalanceSheet:{start_date}:{end_date}"
        rows = report_cell_rows(report, tenant_id, "BalanceSheet", {"start_date": start_date, "end_date": end_date}, "USD")
        results["BalanceSheet"] = store.write(tenant_id, "report_cells", to_table("report_cells", rows),
                                               {"report": "BalanceSheet", "start_date": start_date, "end_date": end_date},
                                               partition=key)
    except Exception:
        pass

    # AR Aging
    try:
        invoices = client.all("invoices", "invoices", {"status": "sent"})
        as_of = end_date
        key = f"AgedReceivables:{as_of}"
        rows = aging_cells(invoices, tenant_id, "AgedReceivables", key, as_of, "USD")
        results["AgedReceivables"] = store.write(tenant_id, "report_cells", to_table("report_cells", rows),
                                                  {"report": "AgedReceivables", "report_date": as_of}, partition=key)
    except Exception:
        pass

    # AP Aging
    try:
        bills = client.all("bills", "bills", {"status": "open"})
        as_of = end_date
        key = f"AgedPayables:{as_of}"
        rows = aging_cells(bills, tenant_id, "AgedPayables", key, as_of, "USD")
        results["AgedPayables"] = store.write(tenant_id, "report_cells", to_table("report_cells", rows),
                                               {"report": "AgedPayables", "report_date": as_of}, partition=key)
    except Exception:
        pass

    return results


def pull_trial_balance(client: ZohoClient, store: SnapshotStore, as_of: date, basis: str = "Accrual") -> tuple:
    """Pull trial balance as of a date."""
    tenant_id = tenant_id_for(client.organization_id)
    report = client.report("reports/trialbalance", {"from_date": as_of.replace(day=1).isoformat(), "to_date": as_of.isoformat()})
    rows = trial_balance_rows(report, tenant_id, {}, as_of)
    params = {"as_of": as_of.isoformat(), "accounting_method": basis}
    return store.write(tenant_id, "trial_balance", to_table("trial_balance", rows), params)


def pull_all(client: ZohoClient, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
    """Pull everything from Zoho Books."""
    settings = company_settings(client)
    results = {
        "settings": settings,
        "master_data": pull_master_data(client, store),
        "budget": pull_budgets(client, store),
        "general_ledger": pull_general_ledger(client, store, start, end, basis),
        "reports": pull_reports(client, store, start.isoformat(), end.isoformat(), basis),
        "trial_balance": pull_trial_balance(client, store, end, basis),
        "notes": ["Zoho Books GL pulled via Journals endpoint."],
    }
    return results


def pull_general_ledger(client: ZohoClient, store: SnapshotStore, start: date, end: date,
                        basis: str = "Accrual", settings: dict = None, accounts: dict = None) -> dict:
    """Pull general ledger from Zoho Books journals."""
    tenant_id = tenant_id_for(client.organization_id)
    if settings is None:
        settings = company_settings(client)
    if accounts is None:
        accounts = accounts_by_id(client)

    journals = client.all("journals", "journals")
    from .reports import journal_rows
    company_name = settings.get("name", "") if isinstance(settings, dict) else settings.name
    currency = settings.get("home_currency", "USD") if isinstance(settings, dict) else settings.home_currency
    rows = journal_rows(journals, tenant_id, company_name, currency, accounts, [], {})
    by_month = defaultdict(list)
    for row in rows:
        by_month[f"{row['transaction_date'].strftime('%Y-%m')}"].append(row)

    results = {}
    for month, month_rows in by_month.items():
        results[month] = store.write(tenant_id, "general_ledger", to_table("general_ledger", month_rows),
                                      {"month": month, "accounting_method": basis}, partition=month)
    return results


def pull_recent(client: ZohoClient, store: SnapshotStore, months, history_start: date, end: date,
                today: date, basis: str = "Accrual") -> dict:
    """Incremental sync: master data, budgets, reports, trial balance, and GL for given months."""
    settings = company_settings(client)
    master = pull_master_data(client, store)
    accounts = accounts_by_id(client)
    ledger = pull_general_ledger(client, store, history_start, end, basis, settings, accounts)
    return {
        "settings": settings,
        "master_data": master,
        "budget": pull_budgets(client, store),
        "general_ledger": ledger,
        "reports": pull_reports(client, store, history_start.isoformat(), end.isoformat(), basis),
        "trial_balance": pull_trial_balance(client, store, today, basis),
    }
