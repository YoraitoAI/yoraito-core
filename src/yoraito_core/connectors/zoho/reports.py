"""Flatten Zoho Books reports into normalized rows."""

from __future__ import annotations

from datetime import date
from decimal import Decimal


def _decimal(value) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    return Decimal(str(value))


def _account_type(zoho_type: str) -> str:
    """Map Zoho account types to normalized classification."""
    mapping = {
        "asset": "Asset", "liability": "Liability", "equity": "Equity",
        "income": "Revenue", "expense": "Expense",
    }
    return mapping.get(zoho_type.lower(), zoho_type)


def trial_balance_rows(report: dict, tenant_id: str, accounts: dict, as_of: date) -> list[dict]:
    """Flatten a Zoho trial balance report into normalized rows."""
    rows = []
    data = report.get("trialbalance", report.get("trial_balance", {}))
    for account in data.get("accounts", []):
        account_id = account.get("account_id", "")
        acc = accounts.get(account_id, {})
        rows.append({
            "tenant_id": tenant_id,
            "source_system": "zoho",
            "as_of": as_of,
            "account_id": account_id,
            "account_code": account.get("account_code", acc.get("account_code", "")),
            "account_name": account.get("account_name", acc.get("account_name", "")),
            "account_type": account.get("account_type", acc.get("account_type", "")),
            "classification": _account_type(account.get("account_type", acc.get("account_type", ""))),
            "debit": _decimal(account.get("debit", 0)),
            "credit": _decimal(account.get("credit", 0)),
            "currency": "USD",
            "source_ref": f"zoho:trialbalance/{account_id}",
        })
    return rows


def report_cell_rows(report: dict, tenant_id: str, report_name: str,
                     params: dict, currency: str) -> list[dict]:
    """Flatten a Zoho report into long-form rows."""
    rows = []
    # Zoho reports have a "report" key with rows
    data = report.get(report_name.lower().replace(" ", ""), report.get("report", report))
    sections = data.get("sections", data.get("rows", []))
    if not sections and isinstance(data, list):
        sections = [{"name": "", "rows": data}]
    for section in sections:
        section_name = section.get("name", section.get("section_name", ""))
        for line in section.get("rows", section.get("columns", [])):
            if isinstance(line, dict):
                rows.append({
                    "tenant_id": tenant_id,
                    "source_system": "zoho",
                    "report_name": report_name,
                    "report_key": f"{report_name}:{params.get('start_date', '')}:{params.get('end_date', '')}",
                    "start_date": params.get("start_date"),
                    "end_date": params.get("end_date"),
                    "basis": params.get("basis", "Accrual"),
                    "currency": currency,
                    "row_index": len(rows),
                    "row_kind": "data",
                    "row_group": section_name,
                    "row_path": section_name,
                    "row_label": line.get("name", line.get("account_name", "")),
                    "row_ref": line.get("account_id", ""),
                    "column_index": 0,
                    "column_key": "value",
                    "column_title": "Value",
                    "column_start": None,
                    "column_end": None,
                    "value_text": str(line.get("value", line.get("balance", ""))),
                    "value_amount": _decimal(line.get("value", line.get("balance", 0))),
                    "source_ref": f"zoho:{report_name}/{line.get('account_id', '')}",
                })
    return rows


def aging_cells(invoices: list[dict], tenant_id: str, report_name: str,
                key: str, as_of: date, currency: str) -> list[dict]:
    """Flatten AR/AP aging into report cells."""
    rows = []
    for inv in invoices:
        rows.append({
            "tenant_id": tenant_id,
            "source_system": "zoho",
            "report_name": report_name,
            "report_key": key,
            "start_date": None,
            "end_date": as_of.isoformat() if isinstance(as_of, date) else str(as_of),
            "basis": "Accrual",
            "currency": currency,
            "row_index": len(rows),
            "row_kind": "data",
            "row_group": "",
            "row_path": "",
            "row_label": inv.get("contact_name", inv.get("customer_name", "")),
            "row_ref": inv.get("invoice_id", inv.get("bill_id", "")),
            "column_index": 0,
            "column_key": "value",
            "column_title": "Value",
            "column_start": None,
            "column_end": None,
            "value_text": str(inv.get("balance", inv.get("total", 0))),
            "value_amount": _decimal(inv.get("balance", inv.get("total", 0))),
            "source_ref": f"zoho:{report_name}/{inv.get('invoice_id', inv.get('bill_id', ''))}",
        })
    return rows


def journal_rows(journals: list[dict], tenant_id: str, company_name: str,
                 currency: str, accounts: dict, tracking: list[str],
                 contacts: dict) -> list[dict]:
    """Flatten Zoho journals into general ledger rows."""
    rows = []
    for journal in journals:
        journal_id = journal.get("journal_id", "")
        journal_date = journal.get("journal_date", "")
        for line in journal.get("journal_lines", []):
            account_id = line.get("account_id", "")
            account = accounts.get(account_id, {})
            account_type = account.get("account_type", "")
            rows.append({
                "tenant_id": tenant_id,
                "source_system": "zoho",
                "transaction_id": journal_id,
                "transaction_type": "Journal",
                "line_item_id": line.get("journal_line_id", f"{journal_id}_{len(rows)}"),
                "transaction_date": date.fromisoformat(journal_date) if isinstance(journal_date, str) and len(journal_date) == 10 else journal_date,
                "posting_date": None,
                "doc_number": journal.get("journal_number", ""),
                "account_id": account_id,
                "account_code": account.get("account_code", ""),
                "account_name": account.get("account_name", ""),
                "account_type": account_type,
                "account_sub_type": None,
                "account_classification": account_type if account_type in ("Asset", "Liability", "Equity", "Revenue", "Expense") else None,
                "debit": _decimal(line.get("debit_amount", 0)),
                "credit": _decimal(line.get("credit_amount", 0)),
                "amount": _decimal(line.get("debit_amount", 0)) - _decimal(line.get("credit_amount", 0)),
                "currency": currency,
                "transaction_currency": currency,
                "exchange_rate": None,
                "entity_name": company_name,
                "contact_type": None,
                "contact_id": None,
                "contact_name": line.get("contact_name", ""),
                "class_id": None,
                "class_name": None,
                "location_id": None,
                "location_name": None,
                "memo": line.get("description", ""),
                "is_adjustment": False,
                "is_deleted": False,
                "updated_at": None,
                "source_ref": f"zoho:Journal/{journal_id}",
            })
    return rows
