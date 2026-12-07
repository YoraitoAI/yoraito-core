"""QuickBooks transaction headers into the normalized ``documents`` table."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from ...storage import SnapshotStore
from ..documents import as_amount, as_date, row, write_documents
from .client import QboClient, QboError

# Every QuickBooks Online transaction entity, in the order the list reads best.
ENTITIES = (
    "Invoice", "SalesReceipt", "CreditMemo", "RefundReceipt", "Estimate",
    "Bill", "VendorCredit", "BillPayment", "Payment", "Purchase", "PurchaseOrder",
    "JournalEntry", "Deposit", "Transfer",
)
TYPES = {
    "Invoice": "Invoice", "SalesReceipt": "Sales Receipt", "CreditMemo": "Credit Note",
    "RefundReceipt": "Refund", "Estimate": "Estimate", "Bill": "Bill", "VendorCredit": "Bill Credit",
    "BillPayment": "Bill Payment", "Payment": "Payment", "Purchase": "Purchase",
    "PurchaseOrder": "Purchase Order", "JournalEntry": "Journal", "Deposit": "Deposit",
    "Transfer": "Transfer",
}
_CONTACTS = (("CustomerRef", "Customer"), ("VendorRef", "Vendor"), ("EntityRef", "Other"),
             ("EmployeeRef", "Employee"))
_OPEN = {"Invoice", "Bill", "VendorCredit", "CreditMemo"}
_POSTED = {"SalesReceipt", "RefundReceipt", "Payment", "BillPayment", "Purchase", "JournalEntry",
           "Deposit", "Transfer"}


def _value(record: dict, *names: str):
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return None


def _contact(record: dict) -> tuple[str | None, str | None, str | None]:
    for key, kind in _CONTACTS:
        ref = record.get(key) or {}
        if isinstance(ref, dict) and ref.get("value"):
            return str(ref["value"]), ref.get("name"), ref.get("type") or kind
    return None, None, None


def _total(record: dict, entity: str) -> Decimal:
    value = _value(record, "TotalAmt", "Amount")
    if value is None and entity == "JournalEntry":
        value = sum((as_amount(line.get("Debit")) for line in record.get("Line") or []), Decimal(0))
    if value is None and record.get("Line"):
        value = sum((as_amount(line.get("Amount")) for line in record.get("Line")), Decimal(0))
    return as_amount(value)


def _status(entity: str, total: Decimal, due: Decimal | None, record: dict) -> str | None:
    explicit = _value(record, "TxnStatus", "POStatus")
    if explicit:
        return str(explicit)
    if entity in _OPEN and due is not None:
        if due <= 0:
            return "Paid"
        if total > 0 and due < total:
            return "Partially Paid"
        return "Open"
    if entity in _POSTED:
        return "Posted"
    return None


def document_rows(records: list[dict], entity: str, tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("Id") or "")
        day = as_date(record.get("TxnDate"))
        if not document_id or day is None:
            continue
        contact_id, contact_name, contact_type = _contact(record)
        total = _total(record, entity)
        due = as_amount(record["Balance"]) if record.get("Balance") is not None else (
            as_amount(record["RemainingCredit"]) if record.get("RemainingCredit") is not None else None)
        paid = None
        if due is not None and entity in _OPEN:
            paid = total - due
        elif entity in _POSTED:
            paid = total
        currency = (record.get("CurrencyRef") or {}).get("value")
        meta = record.get("MetaData") or {}
        rows.append(row(
            tenant_id=tenant_id, source_system="quickbooks", document_id=f"{entity}:{document_id}",
            document_type=TYPES.get(entity, entity), source_type=entity, document_number=record.get("DocNumber"),
            document_date=day, due_date=as_date(record.get("DueDate")), contact_id=contact_id,
            contact_name=contact_name, contact_type=contact_type, status=_status(entity, total, due, record),
            currency=currency, exchange_rate=record.get("ExchangeRate"), total=total, amount_paid=paid,
            amount_due=due, reference=_value(record, "PaymentRefNum", "DocNumber"),
            memo=_value(record, "Memo", "PrivateNote"), created_at=meta.get("CreateTime"),
            updated_at=meta.get("LastUpdatedTime"), source_ref=f"qbo:{entity}/{document_id}",
        ))
    return rows


def pull_documents(client: QboClient, store: SnapshotStore, start: date, end: date) -> dict:
    """Every transaction header dated ``start``..``end``, one partition per month."""
    tenant_id = f"qbo-{client.realm_id}"
    rows = []
    for entity in ENTITIES:
        where = f"TxnDate >= '{start.isoformat()}' AND TxnDate <= '{end.isoformat()}'"
        try:
            records = list(client.query_all(entity, where=where))
        except QboError as exc:
            if exc.status in (400, 403):  # entity not enabled in this company
                continue
            raise
        rows += document_rows(records, entity, tenant_id)
    return write_documents(store, tenant_id, "quickbooks", rows, months=_months(start, end))


def _months(start: date, end: date) -> list[str]:
    out = []
    cursor = start.replace(day=1)
    while cursor <= end:
        out.append(f"{cursor:%Y-%m}")
        cursor = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
    return out
