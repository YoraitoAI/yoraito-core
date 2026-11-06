"""QuickBooks name lists and budgets as rows for ``master_data`` and ``budget``.

Which lists can include inactive records: Intuit's reference marks ``Active``
as filterable for Account, Customer, Vendor, Employee, Item, Class,
Department and Budget, so those are pulled with ``Active IN (true, false)``.
Term, PaymentMethod, TaxCode and TaxRate are pulled without a filter, which
returns active records only, until a sandbox confirms the filter there.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

from ...money import parse_json_amount

# (entity, include inactive)
MASTER_ENTITIES: list[tuple[str, bool]] = [
    ("Account", True),
    ("Customer", True),
    ("Vendor", True),
    ("Employee", True),
    ("Item", True),
    ("Class", True),
    ("Department", True),
    ("Term", False),
    ("PaymentMethod", False),
    ("TaxCode", False),
    ("TaxRate", False),
]

_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december"]


def month_number(value: object, default: int = 1) -> int:
    """QuickBooks sends months as names (CompanyInfo.FiscalYearStartMonth is
    ``"January"``); accept a number too."""
    text = str(value or "").strip().lower()
    if text in _MONTHS:
        return _MONTHS.index(text) + 1
    if text.isdigit() and 1 <= int(text) <= 12:
        return int(text)
    return default


def _updated_at(record: dict) -> datetime | None:
    text = (record.get("MetaData") or {}).get("LastUpdatedTime")
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except ValueError:
        return None


def _code(entity_type: str, record: dict) -> str | None:
    if entity_type == "Account":
        return record.get("AcctNum") or None
    if entity_type == "Item":
        return record.get("Sku") or None
    if entity_type == "Employee":
        return record.get("EmployeeNumber") or None
    return None


def master_data_rows(entity_type: str, records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        entity_id = str(record.get("Id") or "")
        if not entity_id:
            continue
        rows.append(
            {
                "tenant_id": tenant_id,
                "source_system": "quickbooks",
                "entity_type": entity_type,
                "entity_id": entity_id,
                "name": record.get("DisplayName") or record.get("Name") or record.get("CompanyName"),
                "fully_qualified_name": record.get("FullyQualifiedName"),
                "code": _code(entity_type, record),
                "active": record.get("Active"),
                "parent_id": (record.get("ParentRef") or {}).get("value"),
                "updated_at": _updated_at(record),
                "record_json": json.dumps(record, sort_keys=True),
                "source_ref": f"qbo:{entity_type}/{entity_id}",
            }
        )
    return rows


def budget_rows(budgets: list[dict], tenant_id: str) -> list[dict]:
    """One row per budget line. QuickBooks budgets are ProfitAndLoss budgets,
    monthly, quarterly or yearly, optionally split by class, location or customer."""
    rows = []
    for budget in budgets:
        budget_id = str(budget.get("Id") or "")
        for i, detail in enumerate(budget.get("BudgetDetail") or []):
            account = detail.get("AccountRef") or {}
            if not account.get("value") or not detail.get("BudgetDate"):
                continue
            rows.append(
                {
                    "tenant_id": tenant_id,
                    "source_system": "quickbooks",
                    "budget_id": budget_id,
                    "budget_name": budget.get("Name"),
                    "budget_type": budget.get("BudgetType"),
                    "entry_type": budget.get("BudgetEntryType"),
                    "active": budget.get("Active"),
                    "period_date": date.fromisoformat(detail["BudgetDate"]),
                    "account_id": account["value"],
                    "account_name": account.get("name"),
                    "class_id": (detail.get("ClassRef") or {}).get("value"),
                    "location_id": (detail.get("DepartmentRef") or {}).get("value"),
                    "customer_id": (detail.get("CustomerRef") or {}).get("value"),
                    "amount": parse_json_amount(detail.get("Amount") or 0),
                    "source_ref": f"qbo:Budget/{budget_id}#detail={i}",
                }
            )
    return rows
