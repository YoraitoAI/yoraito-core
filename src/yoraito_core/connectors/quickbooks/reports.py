"""Turn QuickBooks report JSON (a tree of sections) into flat rows.

A report has ``Columns.Column`` and ``Rows.Row``. A row is either a data row
(``ColData``) or a section (``Header``, nested ``Rows``, ``Summary``). The
walker keeps the section path so a P&L line still knows it sits under
"Income > Sales". Totals rows are kept but marked, so they can be checked
against the sum of their children instead of trusted.

Intuit's TrialBalance reference example puts every account row at the top
level, with only the GrandTotal as a section. A parser that reads data rows
only inside sections returns no accounts for it; this one reads both shapes.
Amounts are parsed as ``Decimal`` from the report text, never ``float``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from ...money import parse_amount


class ReportError(Exception):
    pass


@dataclass
class ReportRow:
    kind: str  # "data" or "summary"
    path: list[str]
    cells: list[dict]
    group: str = ""
    index: int = 0

    def value(self, i: int) -> str:
        return self.cells[i].get("value", "") if i < len(self.cells) else ""

    def ref(self, i: int) -> str:
        return self.cells[i].get("id", "") if i < len(self.cells) else ""


@dataclass
class FlatReport:
    name: str
    header: dict
    columns: list[dict]
    rows: list[ReportRow] = field(default_factory=list)

    @property
    def currency(self) -> str:
        return self.header.get("Currency", "")

    def no_data(self) -> bool:
        for option in self.header.get("Option", []):
            if option.get("Name") == "NoReportData" and str(option.get("Value")).lower() == "true":
                return True
        return False


def flatten(report: dict) -> FlatReport:
    header = report.get("Header") or {}
    columns = (report.get("Columns") or {}).get("Column") or []
    flat = FlatReport(name=header.get("ReportName", ""), header=header, columns=columns)
    counter = [0]

    def walk(rows: dict | None, path: list[str]) -> None:
        for row in (rows or {}).get("Row") or []:
            if "ColData" in row:
                counter[0] += 1
                flat.rows.append(ReportRow("data", path, row["ColData"], row.get("group", ""), counter[0]))
                continue
            title = ""
            if row.get("Header"):
                title = (row["Header"].get("ColData") or [{}])[0].get("value", "")
            inner = path + [title] if title else path
            walk(row.get("Rows"), inner)
            if row.get("Summary"):
                counter[0] += 1
                flat.rows.append(ReportRow("summary", inner, row["Summary"].get("ColData") or [],
                                           row.get("group", ""), counter[0]))

    walk(report.get("Rows"), [])
    return flat


def column_index(flat: FlatReport, *names: str) -> int:
    wanted = {n.lower() for n in names}
    for i, col in enumerate(flat.columns):
        if (col.get("ColTitle") or "").lower() in wanted or (col.get("ColType") or "").lower() in wanted:
            return i
    raise ReportError(f"{flat.name}: no column named {names}")


def trial_balance_rows(report: dict, tenant_id: str, accounts: dict[str, dict], as_of: date) -> list[dict]:
    """Rows for the ``trial_balance`` table, checked against the report's own total.

    ``accounts`` maps QuickBooks account id to the Account entity, for the
    account number, type and classification the report does not include.
    """
    flat = flatten(report)
    if flat.no_data():
        return []
    debit_col = column_index(flat, "Debit")
    credit_col = column_index(flat, "Credit")
    currency = flat.currency
    if not currency:
        raise ReportError("TrialBalance header has no Currency")

    rows: list[dict] = []
    grand_total: tuple[Decimal, Decimal] | None = None
    end = flat.header.get("EndPeriod", as_of.isoformat())
    for row in flat.rows:
        if row.kind == "summary":
            if row.group == "GrandTotal" or not row.path:
                grand_total = (parse_amount(row.value(debit_col)), parse_amount(row.value(credit_col)))
            continue
        account_id = row.ref(0)
        if not account_id:
            raise ReportError(f"TrialBalance row {row.index} has no account id")
        account = accounts.get(account_id, {})
        rows.append(
            {
                "tenant_id": tenant_id,
                "source_system": "quickbooks",
                "as_of": as_of,
                "account_id": account_id,
                "account_code": account.get("AcctNum") or None,
                "account_name": account.get("FullyQualifiedName") or row.value(0),
                "account_type": account.get("AccountType"),
                "classification": account.get("Classification"),
                "debit": parse_amount(row.value(debit_col)),
                "credit": parse_amount(row.value(credit_col)),
                "currency": currency,
                "source_ref": f"qbo:reports/TrialBalance?end_date={end}#row={row.index}",
            }
        )

    debit = sum((r["debit"] for r in rows), Decimal(0))
    credit = sum((r["credit"] for r in rows), Decimal(0))
    if grand_total is not None and (debit, credit) != grand_total:
        raise ReportError(
            f"TrialBalance rows sum to {debit}/{credit} but the report total is {grand_total[0]}/{grand_total[1]}"
        )
    return rows
