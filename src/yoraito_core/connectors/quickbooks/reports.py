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
    # ids carried by the section headers above this row (e.g. the account of a
    # GeneralLedger section), innermost last
    path_refs: list[str] = field(default_factory=list)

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


def column_meta(column: dict) -> dict[str, str]:
    """A column's ``MetaData`` list as a dict (``ColKey``, ``StartDate``, ``EndDate``)."""
    return {m.get("Name", ""): m.get("Value", "") for m in column.get("MetaData") or []}


def column_keys(flat: FlatReport, requested: list[str] | None = None) -> list[str]:
    """The key of each column: its ``ColKey`` metadata when QuickBooks sends
    one, otherwise the requested column at that position, otherwise the title."""
    keys = []
    for i, column in enumerate(flat.columns):
        key = column_meta(column).get("ColKey")
        if not key and requested and i < len(requested):
            key = requested[i]
        keys.append(key or column.get("ColTitle") or column.get("ColType") or f"col{i}")
    return keys


def flatten(report: dict) -> FlatReport:
    header = report.get("Header") or {}
    columns = (report.get("Columns") or {}).get("Column") or []
    flat = FlatReport(name=header.get("ReportName", ""), header=header, columns=columns)
    counter = [0]

    def walk(rows: dict | None, path: list[str], refs: list[str]) -> None:
        for row in (rows or {}).get("Row") or []:
            if "ColData" in row:
                counter[0] += 1
                flat.rows.append(ReportRow("data", path, row["ColData"], row.get("group", ""), counter[0], refs))
                continue
            title, ref = "", ""
            if row.get("Header"):
                first = (row["Header"].get("ColData") or [{}])[0]
                title, ref = first.get("value", ""), first.get("id", "")
            inner = path + [title] if title else path
            inner_refs = refs + [ref] if title else refs
            walk(row.get("Rows"), inner, inner_refs)
            if row.get("Summary"):
                counter[0] += 1
                flat.rows.append(ReportRow("summary", inner, row["Summary"].get("ColData") or [],
                                           row.get("group", ""), counter[0], inner_refs))

    walk(report.get("Rows"), [], [])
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


# -- any report, in long form -------------------------------------------------------


def _date_or_none(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def report_cell_rows(report: dict, tenant_id: str, report_key: str, basis: str | None = None) -> list[dict]:
    """Rows for the ``report_cells`` table: one per report row and column.

    Column 0 is the row label and becomes ``row_label``/``row_ref``. Money
    columns get ``value_amount``; a blank money cell stays blank, not zero.
    """
    flat = flatten(report)
    if flat.no_data():
        return []
    keys = column_keys(flat)
    start = _date_or_none(flat.header.get("StartPeriod"))
    end = _date_or_none(flat.header.get("EndPeriod"))
    out = []
    for row in flat.rows:
        for i in range(1, len(flat.columns)):
            column = flat.columns[i]
            meta = column_meta(column)
            text = row.value(i)
            is_money = (column.get("ColType") or "").lower() == "money"
            out.append(
                {
                    "tenant_id": tenant_id,
                    "source_system": "quickbooks",
                    "report_name": flat.name,
                    "report_key": report_key,
                    "start_date": start,
                    "end_date": end,
                    "basis": basis or flat.header.get("ReportBasis"),
                    "currency": flat.currency or None,
                    "row_index": row.index,
                    "row_kind": row.kind,
                    "row_group": row.group or None,
                    "row_path": " > ".join(row.path) or None,
                    "row_label": row.value(0) or None,
                    "row_ref": row.ref(0) or None,
                    "column_index": i,
                    "column_key": keys[i],
                    "column_title": column.get("ColTitle") or None,
                    "column_start": _date_or_none(meta.get("StartDate")),
                    "column_end": _date_or_none(meta.get("EndDate")),
                    "value_text": text or None,
                    "value_amount": parse_amount(text) if is_money and text.strip() else None,
                    "source_ref": f"qbo:reports/{flat.name}?key={report_key}#row={row.index}&col={i}",
                }
            )
    return out


def check_balance_sheet(report: dict) -> None:
    """Total assets must equal total liabilities and equity in every column."""
    flat = flatten(report)
    totals = {r.group: r for r in flat.rows if r.kind == "summary" and r.group in ("TotalAssets", "TotalLiabilitiesAndEquity")}
    if len(totals) < 2:
        return
    assets, other = totals["TotalAssets"], totals["TotalLiabilitiesAndEquity"]
    for i in range(1, len(flat.columns)):
        a, b = parse_amount(assets.value(i)), parse_amount(other.value(i))
        if a != b:
            title = flat.columns[i].get("ColTitle") or f"column {i}"
            raise ReportError(f"BalanceSheet {title}: total assets {a} but liabilities and equity {b}")


# -- general ledger -------------------------------------------------------------------

_CONTACT_COLUMNS = (("cust_name", "Customer"), ("vend_name", "Vendor"), ("emp_name", "Employee"))


def general_ledger_columns(multicurrency: bool, class_tracking: bool, location_tracking: bool) -> list[str]:
    """Columns to request from the GeneralLedger report.

    Names from Intuit's GeneralLedger reference: with multicurrency on, the
    debit and credit columns are ``debt_home_amt``/``credit_home_amt`` and
    ``currency``/``exch_rate`` exist; ``klass_name`` and ``dept_name`` exist only
    when class or location tracking is on.
    """
    columns = ["tx_date", "txn_type", "doc_num", "is_adj", "cust_name", "vend_name", "emp_name",
               "memo", "account_name"]
    if class_tracking:
        columns.append("klass_name")
    if location_tracking:
        columns.append("dept_name")
    if multicurrency:
        columns += ["debt_home_amt", "credit_home_amt", "currency", "exch_rate"]
    else:
        columns += ["debt_amt", "credit_amt"]
    return columns


def _flag(text: str) -> bool | None:
    lowered = (text or "").strip().lower()
    if lowered in ("yes", "true", "1"):
        return True
    if lowered in ("no", "false", "0", ""):
        return False
    return None


def general_ledger_rows(report: dict, tenant_id: str, entity_name: str, accounts: dict[str, dict],
                        requested: list[str]) -> list[dict]:
    """Rows for the ``general_ledger`` table from one GeneralLedger report.

    Every posting line in the period comes out once, under its account, with
    the transaction id QuickBooks puts on the transaction-type cell. Amounts
    are in the home currency. The result must balance (every transaction
    does), otherwise the parse is wrong and this raises.
    """
    flat = flatten(report)
    if flat.no_data():
        return []
    keys = column_keys(flat, requested)
    col = {key: i for i, key in enumerate(keys)}
    home = flat.currency
    if not home:
        raise ReportError("GeneralLedger header has no Currency")
    debit_key = "debt_home_amt" if "debt_home_amt" in col else "debt_amt"
    credit_key = "credit_home_amt" if "credit_home_amt" in col else "credit_amt"
    for needed in ("tx_date", "txn_type", "account_name", debit_key, credit_key):
        if needed not in col:
            raise ReportError(f"GeneralLedger report has no {needed} column")

    def cell(row: ReportRow, key: str) -> tuple[str, str]:
        i = col.get(key)
        return (row.value(i), row.ref(i)) if i is not None else ("", "")

    start, end = flat.header.get("StartPeriod", ""), flat.header.get("EndPeriod", "")
    seen: dict[tuple[str, str], int] = {}
    rows: list[dict] = []
    for row in flat.rows:
        if row.kind != "data":
            continue
        debit = parse_amount(cell(row, debit_key)[0])
        credit = parse_amount(cell(row, credit_key)[0])
        txn_type, txn_id = cell(row, "txn_type")
        if not txn_id:
            if debit or credit:
                raise ReportError(f"GeneralLedger row {row.index} has an amount but no transaction id")
            continue  # beginning-balance and spacer rows
        tx_date = _date_or_none(cell(row, "tx_date")[0])
        if tx_date is None:
            raise ReportError(f"GeneralLedger row {row.index} has no transaction date")
        account_label, account_id = cell(row, "account_name")
        account_id = account_id or next((r for r in reversed(row.path_refs) if r), "")
        if not account_id:
            raise ReportError(f"GeneralLedger row {row.index} has no account id")
        account = accounts.get(account_id, {})
        n = seen.get((txn_id, account_id), 0)
        seen[(txn_id, account_id)] = n + 1

        contact_type = contact_id = contact_name = None
        for key, kind in _CONTACT_COLUMNS:
            name, ref = cell(row, key)
            if name or ref:
                contact_type, contact_id, contact_name = kind, ref or None, name or None
                break
        class_name, class_id = cell(row, "klass_name")
        location_name, location_id = cell(row, "dept_name")
        txn_currency = cell(row, "currency")[0] or home
        rate_text = cell(row, "exch_rate")[0]

        rows.append(
            {
                "tenant_id": tenant_id,
                "source_system": "quickbooks",
                "transaction_id": txn_id,
                "transaction_type": txn_type or "Unknown",
                "line_item_id": f"{account_id}:{n}",
                "transaction_date": tx_date,
                "posting_date": None,
                "doc_number": cell(row, "doc_num")[0] or None,
                "account_id": account_id,
                "account_code": account.get("AcctNum") or None,
                "account_name": account.get("FullyQualifiedName") or account_label or account_id,
                "account_type": account.get("AccountType") or "Unknown",
                "account_sub_type": account.get("AccountSubType"),
                "account_classification": account.get("Classification"),
                "debit": debit,
                "credit": credit,
                "amount": debit - credit,
                "currency": home,
                "transaction_currency": txn_currency,
                "exchange_rate": Decimal(rate_text) if rate_text.strip() else None,
                "entity_name": entity_name,
                "contact_type": contact_type,
                "contact_id": contact_id,
                "contact_name": contact_name,
                "class_id": class_id or None,
                "class_name": class_name or None,
                "location_id": location_id or None,
                "location_name": location_name or None,
                "memo": cell(row, "memo")[0] or None,
                "is_adjustment": _flag(cell(row, "is_adj")[0]),
                "is_deleted": False,
                "updated_at": None,
                "source_ref": f"qbo:reports/GeneralLedger?start_date={start}&end_date={end}#row={row.index}",
            }
        )

    debits = sum((r["debit"] for r in rows), Decimal(0))
    credits = sum((r["credit"] for r in rows), Decimal(0))
    if debits != credits:
        raise ReportError(f"GeneralLedger {start}..{end} does not balance: debits {debits}, credits {credits}")
    return rows
