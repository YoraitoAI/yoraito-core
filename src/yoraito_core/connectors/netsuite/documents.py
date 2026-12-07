"""NetSuite transaction headers into the normalized ``documents`` table."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from ...storage import SnapshotStore
from ..documents import as_amount, as_date, row, write_documents
from .client import NetSuiteClient, NetSuiteError, SuiteQLTooManyResults


def document_type(type_name: str) -> str:
    name = (type_name or "").strip().lower()
    if "payment" in name or name in ("check", "bill pay"):
        return "Payment"
    if "credit memo" in name:
        return "Credit Note"
    if "vendor credit" in name:
        return "Bill Credit"
    if "invoice" in name:
        return "Invoice"
    if "bill" in name:
        return "Bill"
    if "purchase order" in name:
        return "Purchase Order"
    if "sales order" in name:
        return "Sales Order"
    if "cash sale" in name:
        return "Sales Receipt"
    if "journal" in name:
        return "Journal"
    if "deposit" in name:
        return "Deposit"
    if "transfer" in name:
        return "Transfer"
    if "expense report" in name:
        return "Expense"
    if "paycheck" in name:
        return "Payroll"
    return type_name.strip() or "Other"


def contact_type(type_name: str) -> str | None:
    name = (type_name or "").lower()
    if any(word in name for word in ("invoice", "cash sale", "credit memo", "sales order", "return")):
        return "Customer"
    if any(word in name for word in ("bill", "vendor", "purchase order", "check")):
        return "Vendor"
    if any(word in name for word in ("paycheck", "expense report")):
        return "Employee"
    return None


def document_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("tran_id") or "")
        day = as_date(record.get("trandate"))
        if not document_id or day is None:
            continue
        type_name = str(record.get("type_name") or record.get("tran_type") or "")
        rate = as_amount(record.get("exchangerate")) or Decimal(1)
        total = as_amount(record.get("foreigntotal")) * rate
        due = None
        if record.get("foreignamountunpaid") not in (None, ""):
            due = as_amount(record.get("foreignamountunpaid")) * rate
        rows.append(row(
            tenant_id=tenant_id, source_system="netsuite", document_id=f"transaction:{document_id}",
            document_type=document_type(type_name), source_type=type_name,
            document_number=record.get("tranid"), document_date=day, due_date=as_date(record.get("duedate")),
            contact_id=str(record["entity"]) if record.get("entity") else None,
            contact_name=record.get("entity_name"), contact_type=contact_type(type_name),
            status=record.get("status_name") or record.get("status_id"), currency=record.get("currency"),
            exchange_rate=rate, total=total, amount_paid=(total - due) if due is not None else total,
            amount_due=due, memo=record.get("memo"), created_at=record.get("createddate"),
            updated_at=record.get("lastmodifieddate"), source_ref=f"netsuite:transaction/{document_id}",
        ))
    return rows


def pull_documents(client: NetSuiteClient, store: SnapshotStore, tenant_id: str, subsidiary_id: str | None,
                   start: date, end: date) -> dict:
    """Every transaction header dated ``start``..``end``, one partition per month."""
    sql = ("SELECT t.id AS tran_id, t.tranid AS tranid, t.type AS tran_type, BUILTIN.DF(t.type) AS type_name,"
           " TO_CHAR(t.trandate, 'YYYY-MM-DD') AS trandate, TO_CHAR(t.duedate, 'YYYY-MM-DD') AS duedate,"
           " t.entity AS entity, BUILTIN.DF(t.entity) AS entity_name, BUILTIN.DF(t.status) AS status_name,"
           " t.status AS status_id, c.symbol AS currency, t.exchangerate AS exchangerate,"
           " t.foreigntotal AS foreigntotal, t.foreignamountunpaid AS foreignamountunpaid, t.memo AS memo,"
           " TO_CHAR(t.createddate, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS createddate,"
           " TO_CHAR(t.lastmodifieddate, 'YYYY-MM-DD\"T\"HH24:MI:SS') AS lastmodifieddate"
           " FROM transaction t LEFT JOIN currency c ON c.id = t.currency"
           " WHERE t.voided = 'F'"
           f" AND t.trandate BETWEEN TO_DATE('{start.isoformat()}', 'YYYY-MM-DD')"  # nosec B608
           f" AND TO_DATE('{end.isoformat()}', 'YYYY-MM-DD')")  # nosec B608
    if subsidiary_id:
        sql += (" AND EXISTS (SELECT 1 FROM transactionline tl WHERE tl.transaction = t.id"  # nosec B608
                f" AND tl.subsidiary = {subsidiary_id})")  # nosec B608 - validated internal id
    sql += " ORDER BY t.id"
    try:
        records = client.all(sql)
    except SuiteQLTooManyResults:
        records = []
        for key in _months(start, end):
            year, month = int(key[:4]), int(key[5:7])
            first = date(year, month, 1)
            last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
            month_sql = sql.replace(  # nosec B608
                f"TO_DATE('{start.isoformat()}', 'YYYY-MM-DD')",
                f"TO_DATE('{first.isoformat()}', 'YYYY-MM-DD')").replace(
                f"TO_DATE('{end.isoformat()}', 'YYYY-MM-DD')",
                f"TO_DATE('{min(last, end).isoformat()}', 'YYYY-MM-DD')")
            try:
                records += client.all(month_sql)
            except SuiteQLTooManyResults:
                continue
    except NetSuiteError as exc:
        if exc.status not in (400, 403):
            raise
        return {}
    return write_documents(store, tenant_id, "netsuite", document_rows(records, tenant_id),
                           months=_months(start, end))


def _months(start: date, end: date) -> list[str]:
    out = []
    cursor = start.replace(day=1)
    while cursor <= end:
        out.append(f"{cursor:%Y-%m}")
        cursor = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
    return out
