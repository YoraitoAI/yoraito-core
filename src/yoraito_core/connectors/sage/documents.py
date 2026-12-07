"""Sage Accounting transaction headers into the normalized ``documents`` table."""

from __future__ import annotations

from datetime import date

from ...storage import SnapshotStore
from ..documents import as_amount, as_date, row, write_documents
from .client import SageClient, SageError

ENDPOINTS = (  # (path, document type, contact type)
    ("sales_invoices", "Invoice", "Customer"),
    ("purchase_invoices", "Bill", "Vendor"),
    ("sales_credit_notes", "Credit Note", "Customer"),
    ("purchase_credit_notes", "Bill Credit", "Vendor"),
    ("payments", "Payment", "Vendor"),
    ("receipts", "Receipt", "Customer"),
    ("other_payments", "Payment", None),
    ("other_receipts", "Receipt", None),
    ("bank_transactions", "Bank Transaction", None),
    ("bank_transfers", "Transfer", None),
    ("journal_entries", "Journal", None),
)


def _ref(value) -> tuple[str | None, str | None]:
    if isinstance(value, dict):
        ref_id = value.get("id")
        return (str(ref_id) if ref_id not in (None, "") else None), value.get("displayed_as")
    return (str(value) if value not in (None, "") else None), None


def _first(record: dict, *names: str):
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return None


def _status(record: dict) -> str | None:
    status_id, status_name = _ref(record.get("status"))
    text = status_name or status_id
    return text.replace("_", " ").title() if text else None


def _amount(record: dict, *names: str):
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return as_amount(value)
    return None


def document_rows(records: list[dict], document_type: str, contact_type: str | None,
                  tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        if record.get("deleted_at"):
            continue
        document_id = str(record.get("id") or "")
        day = as_date(record.get("date"))
        if not document_id or day is None:
            continue
        contact_id, contact_name = _ref(record.get("contact"))
        contact_name = contact_name or record.get("contact_name")
        total = _amount(record, "base_currency_total_amount", "total_amount", "amount", "total")
        due = _amount(record, "base_currency_outstanding_amount", "outstanding_amount")
        paid = _amount(record, "base_currency_amount_paid", "amount_paid")
        if paid is None and due is not None and total is not None:
            paid = total - due
        rows.append(row(
            tenant_id=tenant_id, source_system="sage", document_id=f"{document_type}:{document_id}",
            document_type=document_type, source_type=document_type.lower().replace(" ", "_"),
            document_number=_first(record, "invoice_number", "credit_note_number", "payment_number",
                                    "receipt_number", "bank_transaction_number", "journal_number",
                                    "reference", "displayed_as"),
            document_date=day, due_date=as_date(record.get("due_date")), contact_id=contact_id,
            contact_name=contact_name, contact_type=contact_type, status=_status(record),
            currency=(_ref(record.get("currency"))[0] or record.get("currency_id")),
            exchange_rate=record.get("exchange_rate"), total=total or 0, amount_paid=paid,
            amount_due=due, reference=record.get("reference"), memo=_first(record, "notes", "description"),
            created_at=record.get("created_at"), updated_at=record.get("updated_at"),
            source_ref=f"sage:{document_type}/{document_id}",
        ))
    return rows


def pull_documents(client: SageClient, store: SnapshotStore, start: date, end: date) -> dict:
    """Every document dated ``start``..``end``, one partition per month."""
    tenant_id = f"sage-{client.business_id}"
    rows = []
    for path, document_type, contact_type in ENDPOINTS:
        try:
            records = list(client.paged(path, {"attributes": "all"}))
        except SageError as exc:
            if exc.status in (400, 403, 404):  # area not in the user's role, or not in this country
                continue
            raise
        chosen = [r for r in records
                  if (as_date(r.get("date")) is not None and start <= as_date(r.get("date")) <= end)]
        rows += document_rows(chosen, document_type, contact_type, tenant_id)
    return write_documents(store, tenant_id, "sage", rows, months=_months(start, end))


def _months(start: date, end: date) -> list[str]:
    out = []
    cursor = start.replace(day=1)
    while cursor <= end:
        out.append(f"{cursor:%Y-%m}")
        cursor = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
    return out
