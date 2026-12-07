"""Zoho Books transaction headers into the normalized ``documents`` table.

Zoho keeps each document type on its own list endpoint. Amounts are taken in
the organisation's base currency (``bcy_*`` fields) when Zoho sends them, so
the column adds up across currencies.
"""

from __future__ import annotations

from datetime import date

from ...storage import SnapshotStore
from ..documents import as_amount, as_date, row, write_documents
from .client import ZohoClient, ZohoError

ENDPOINTS = (  # (path, response key, document type, contact type)
    ("invoices", "invoices", "Invoice", "Customer"),
    ("bills", "bills", "Bill", "Vendor"),
    ("creditnotes", "creditnotes", "Credit Note", "Customer"),
    ("vendorcredits", "vendorcredits", "Bill Credit", "Vendor"),
    ("customerpayments", "customerpayments", "Payment", "Customer"),
    ("vendorpayments", "vendorpayments", "Payment", "Vendor"),
    ("banktransactions", "banktransactions", "Bank Transaction", None),
    ("journals", "journals", "Journal", None),
    ("expenses", "expenses", "Expense", "Vendor"),
    ("purchaseorders", "purchaseorders", "Purchase Order", "Vendor"),
    ("salesorders", "salesorders", "Sales Order", "Customer"),
    ("estimates", "estimates", "Estimate", "Customer"),
    ("retainerinvoices", "retainerinvoices", "Retainer Invoice", "Customer"),
    ("deliverychallans", "deliverychallans", "Delivery Challan", "Customer"),
    ("recurringinvoices", "recurringinvoices", "Recurring Invoice", "Customer"),
    ("recurringbills", "recurringbills", "Recurring Bill", "Vendor"),
    ("recurringexpenses", "recurringexpenses", "Recurring Expense", "Vendor"),
)
STATUS = {
    "draft": "Draft", "sent": "Sent", "viewed": "Viewed", "overdue": "Overdue", "paid": "Paid",
    "partially_paid": "Partially Paid", "void": "Void", "open": "Open", "closed": "Closed",
    "cancelled": "Cancelled", "pending": "Pending", "billed": "Billed", "invoiced": "Invoiced",
}


def _title(value) -> str | None:
    text = str(value or "").strip()
    return STATUS.get(text.lower(), text.replace("_", " ").title() if text else None)


def _first(record: dict, *names: str):
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return None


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
        document_id = str(_first(record, "invoice_id", "bill_id", "creditnote_id", "vendor_credit_id",
                                 "vendorcredit_id", "payment_id", "transaction_id", "journal_id", "expense_id",
                                 "purchaseorder_id", "salesorder_id", "estimate_id", "retainerinvoice_id",
                                 "deliverychallan_id", "recurring_invoice_id", "recurring_bill_id",
                                 "recurring_expense_id") or "")
        day = as_date(_first(record, "date", "journal_date", "transaction_date", "start_date",
                             "next_invoice_date", "next_bill_date"))
        if not document_id or day is None:
            continue
        customer = contact_type == "Customer"
        contact_id = _first(record, "customer_id" if customer else "vendor_id", "contact_id", "vendor_id",
                            "customer_id")
        contact_name = _first(record, "customer_name" if customer else "vendor_name", "contact_name",
                              "vendor_name", "customer_name")
        rate = as_amount(record.get("exchange_rate")) or 1
        total = _amount(record, "bcy_total")
        if total is None:
            total = (_amount(record, "total", "amount") or 0) * rate
        due = _amount(record, "bcy_balance")
        if due is None:
            due = _amount(record, "balance")
            due = None if due is None else due * rate
        paid = _amount(record, "bcy_amount_paid")
        if paid is None:
            paid = _amount(record, "amount_paid")
            paid = None if paid is None else paid * rate
        if paid is None and due is not None and total is not None:
            paid = total - due
        currency = _first(record, "currency_code", "currency")
        rows.append(row(
            tenant_id=tenant_id, source_system="zoho", document_id=f"{document_type}:{document_id}",
            document_type=document_type, source_type=document_type.lower().replace(" ", "_"),
            document_number=_first(record, "invoice_number", "bill_number", "creditnote_number",
                                    "vendor_credit_number", "vendorcredit_number", "payment_number",
                                    "journal_number", "expense_number", "purchaseorder_number",
                                    "salesorder_number", "estimate_number", "retainerinvoice_number",
                                    "deliverychallan_number", "recurrence_name", "recurring_invoice_number",
                                    "recurring_bill_number", "recurring_expense_number", "reference_number"),
            document_date=day, due_date=as_date(_first(record, "due_date", "delivery_date", "expiry_date")),
            contact_id=contact_id, contact_name=contact_name,
            contact_type=contact_type if (contact_id or contact_name) else None,
            status=_title(_first(record, "status")), currency=currency,
            exchange_rate=_first(record, "exchange_rate"), total=total or 0, amount_paid=paid,
            amount_due=due, reference=_first(record, "reference_number", "reference"),
            memo=_first(record, "notes", "description"),
            created_at=_first(record, "created_time"), updated_at=_first(record, "last_modified_time"),
            source_ref=f"zoho:{document_type}/{document_id}",
        ))
    return rows


def pull_documents(client: ZohoClient, store: SnapshotStore, start: date, end: date) -> dict:
    """Every document dated ``start``..``end``, one partition per month."""
    tenant_id = f"zoho-{client.organization_id}"
    rows = []
    for path, key, document_type, contact_type in ENDPOINTS:
        try:
            records = list(client.paged(path, key))
        except ZohoError as exc:
            if exc.status in (400, 403, 404):  # endpoint not available or not permitted
                continue
            raise
        chosen = []
        for record in records:
            day = as_date(_first(record, "date", "journal_date", "transaction_date"))
            if day is not None and start <= day <= end:
                chosen.append(record)
        rows += document_rows(chosen, document_type, contact_type, tenant_id)
    return write_documents(store, tenant_id, "zoho", rows, months=_months(start, end))


def _months(start: date, end: date) -> list[str]:
    out = []
    cursor = start.replace(day=1)
    while cursor <= end:
        out.append(f"{cursor:%Y-%m}")
        cursor = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
    return out
