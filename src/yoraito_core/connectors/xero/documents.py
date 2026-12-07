"""Xero transaction headers into the normalized ``documents`` table.

Xero keeps invoices, bills and their credit notes in one ``Invoices``
endpoint, so the document type comes from the invoice's ``Type``. Payments,
bank transactions, purchase orders and manual journals have their own
endpoints.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from ...storage import SnapshotStore
from ..documents import as_amount, row, write_documents
from .client import XeroClient, XeroError
from .reports import parse_xero_date

CENT4 = Decimal("0.0001")


def _base(value, rate) -> Decimal | None:
    """A transaction-currency amount in the organisation's base currency."""
    if value is None:
        return None
    return (as_amount(value) / (rate or Decimal(1))).quantize(CENT4)


INVOICE_TYPES = {
    "ACCREC": "Invoice", "ACCPAY": "Bill", "ACCRECCREDIT": "Credit Note", "ACCPAYCREDIT": "Bill Credit",
}
BANK_TYPES = {"RECEIVE": "Receipt", "SPEND": "Payment", "TRANSFER": "Transfer"}
STATUS = {
    "DRAFT": "Draft", "SUBMITTED": "Submitted", "AUTHORISED": "Authorised", "PAID": "Paid",
    "VOIDED": "Voided", "DELETED": "Deleted",
}


def _title(value) -> str | None:
    text = str(value or "").strip()
    return STATUS.get(text.upper(), text.title() if text else None)


def _contact(record: dict) -> tuple[str | None, str | None]:
    contact = record.get("Contact") or {}
    if not isinstance(contact, dict):
        return None, None
    return (str(contact["ContactID"]) if contact.get("ContactID") else None), contact.get("Name")


def _invoice_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("InvoiceID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        contact_id, contact_name = _contact(record)
        rate = as_amount(record.get("CurrencyRate")) or Decimal(1)
        total = _base(record.get("Total"), rate) or Decimal(0)
        due = _base(record.get("AmountDue"), rate)
        paid = _base(record.get("AmountPaid"), rate)
        source_type = str(record.get("Type") or "")
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"Invoice:{document_id}",
            document_type=INVOICE_TYPES.get(source_type, "Invoice"), source_type=source_type,
            document_number=record.get("InvoiceNumber"), document_date=day,
            due_date=parse_xero_date(record.get("DueDate")), contact_id=contact_id, contact_name=contact_name,
            contact_type=("Customer" if source_type in ("ACCREC", "ACCRECCREDIT")
                          else "Vendor" if source_type in ("ACCPAY", "ACCPAYCREDIT") else None),
            status=_title(record.get("Status")), currency=record.get("CurrencyCode"),
            exchange_rate=rate, total=total, amount_paid=paid, amount_due=due,
            reference=record.get("Reference"), memo=record.get("Reference"),
            updated_at=record.get("UpdatedDateUTC"), source_ref=f"xero:Invoice/{document_id}",
        ))
    return rows


def _payment_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("PaymentID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        invoice = record.get("Invoice") or record.get("CreditNote") or {}
        contact = invoice.get("Contact") if isinstance(invoice, dict) else {}
        contact = contact if isinstance(contact, dict) else {}
        rate = as_amount(record.get("CurrencyRate")) or Decimal(1)
        amount = _base(record.get("Amount"), rate) or Decimal(0)
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"Payment:{document_id}",
            document_type="Payment", source_type="PAYMENT", document_number=record.get("Reference"),
            document_date=day, contact_id=str(contact["ContactID"]) if contact.get("ContactID") else None,
            contact_name=contact.get("Name"),
            contact_type=("Customer" if invoice.get("Type") in ("ACCREC", "ACCRECCREDIT")
                          else "Vendor" if invoice.get("Type") in ("ACCPAY", "ACCPAYCREDIT") else None),
            status=_title(record.get("Status")), currency=record.get("CurrencyCode"),
            exchange_rate=rate, total=amount, amount_paid=amount, reference=record.get("Reference"),
            source_ref=f"xero:Payment/{document_id}",
        ))
    return rows


def _bank_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("BankTransactionID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        contact_id, contact_name = _contact(record)
        source_type = str(record.get("Type") or "")
        rate = as_amount(record.get("CurrencyRate")) or Decimal(1)
        total = _base(record.get("Total"), rate) or Decimal(0)
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"BankTransaction:{document_id}",
            document_type=BANK_TYPES.get(source_type, "Bank Transaction"), source_type=source_type,
            document_number=record.get("Reference"), document_date=day, contact_id=contact_id,
            contact_name=contact_name,
            contact_type=("Customer" if source_type == "RECEIVE" else "Vendor" if source_type == "SPEND" else None),
            status=_title(record.get("Status")), currency=record.get("CurrencyCode"),
            exchange_rate=rate, total=total, amount_paid=total,
            reference=record.get("Reference"), memo=record.get("Reference"),
            updated_at=record.get("UpdatedDateUTC"), source_ref=f"xero:BankTransaction/{document_id}",
        ))
    return rows


def _purchase_order_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("PurchaseOrderID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        contact_id, contact_name = _contact(record)
        rate = as_amount(record.get("CurrencyRate")) or Decimal(1)
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"PurchaseOrder:{document_id}",
            document_type="Purchase Order", source_type="PURCHASEORDER",
            document_number=record.get("PurchaseOrderNumber"), document_date=day,
            due_date=parse_xero_date(record.get("DeliveryDate")), contact_id=contact_id,
            contact_name=contact_name, contact_type="Vendor", status=_title(record.get("Status")),
            currency=record.get("CurrencyCode"), exchange_rate=rate,
            total=_base(record.get("Total"), rate) or Decimal(0), reference=record.get("Reference"),
            updated_at=record.get("UpdatedDateUTC"), source_ref=f"xero:PurchaseOrder/{document_id}",
        ))
    return rows


def _transfer_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("BankTransferID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"BankTransfer:{document_id}",
            document_type="Transfer", source_type="BANKTRANSFER", document_number=record.get("Reference"),
            document_date=day, status="Posted", total=as_amount(record.get("Amount")),
            amount_paid=as_amount(record.get("Amount")), reference=record.get("Reference"),
            source_ref=f"xero:BankTransfer/{document_id}",
        ))
    return rows


def _journal_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("ManualJournalID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        total = sum((as_amount(line.get("LineAmount")) for line in record.get("JournalLines") or []
                     if as_amount(line.get("LineAmount")) > 0), Decimal(0))
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"ManualJournal:{document_id}",
            document_type="Journal", source_type="MANUALJOURNAL", document_number=record.get("Narration"),
            document_date=day, status=_title(record.get("Status")), total=total,
            memo=record.get("Narration"), updated_at=record.get("UpdatedDateUTC"),
            source_ref=f"xero:ManualJournal/{document_id}",
        ))
    return rows


def _overpayment_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("OverpaymentID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        contact_id, contact_name = _contact(record)
        source_type = str(record.get("Type") or "")
        rate = as_amount(record.get("CurrencyRate")) or Decimal(1)
        total = _base(record.get("Total"), rate) or Decimal(0)
        due = _base(record.get("RemainingCredit"), rate)
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"Overpayment:{document_id}",
            document_type="Overpayment", source_type=source_type, document_number=record.get("Reference"),
            document_date=day, contact_id=contact_id, contact_name=contact_name,
            contact_type=("Customer" if source_type.startswith("RECEIVE") else
                          "Vendor" if source_type.startswith("SPEND") else None),
            status=_title(record.get("Status")), currency=record.get("CurrencyCode"), exchange_rate=rate,
            total=total, amount_paid=(total - due) if due is not None else None, amount_due=due,
            reference=record.get("Reference"), updated_at=record.get("UpdatedDateUTC"),
            source_ref=f"xero:Overpayment/{document_id}",
        ))
    return rows


def _prepayment_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("PrepaymentID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        contact_id, contact_name = _contact(record)
        source_type = str(record.get("Type") or "")
        rate = as_amount(record.get("CurrencyRate")) or Decimal(1)
        total = _base(record.get("Total"), rate) or Decimal(0)
        due = _base(record.get("RemainingCredit"), rate)
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"Prepayment:{document_id}",
            document_type="Prepayment", source_type=source_type, document_number=record.get("Reference"),
            document_date=day, contact_id=contact_id, contact_name=contact_name,
            contact_type=("Customer" if source_type.startswith("RECEIVE") else
                          "Vendor" if source_type.startswith("SPEND") else None),
            status=_title(record.get("Status")), currency=record.get("CurrencyCode"), exchange_rate=rate,
            total=total, amount_paid=(total - due) if due is not None else None, amount_due=due,
            reference=record.get("Reference"), updated_at=record.get("UpdatedDateUTC"),
            source_ref=f"xero:Prepayment/{document_id}",
        ))
    return rows


def _batch_payment_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("BatchPaymentID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"BatchPayment:{document_id}",
            document_type="Batch Payment", source_type="BATCHPAYMENT", document_number=record.get("Reference"),
            document_date=day, status=_title(record.get("Status")),
            total=as_amount(record.get("TotalAmount")), amount_paid=as_amount(record.get("TotalAmount")),
            reference=record.get("Reference"), updated_at=record.get("UpdatedDateUTC"),
            source_ref=f"xero:BatchPayment/{document_id}",
        ))
    return rows


def _quote_rows(records: list[dict], tenant_id: str) -> list[dict]:
    rows = []
    for record in records:
        document_id = str(record.get("QuoteID") or "")
        day = parse_xero_date(record.get("Date"))
        if not document_id or day is None:
            continue
        contact_id, contact_name = _contact(record)
        rate = as_amount(record.get("CurrencyRate")) or Decimal(1)
        rows.append(row(
            tenant_id=tenant_id, source_system="xero", document_id=f"Quote:{document_id}",
            document_type="Quote", source_type="QUOTE", document_number=record.get("QuoteNumber"),
            document_date=day, due_date=parse_xero_date(record.get("ExpiryDate")), contact_id=contact_id,
            contact_name=contact_name, contact_type="Customer", status=_title(record.get("Status")),
            currency=record.get("CurrencyCode"), exchange_rate=rate,
            total=_base(record.get("Total"), rate) or Decimal(0), reference=record.get("Reference"),
            updated_at=record.get("UpdatedDateUTC"), source_ref=f"xero:Quote/{document_id}",
        ))
    return rows


def _filtered(records: list[dict], start: date, end: date) -> list[dict]:
    out = []
    for record in records:
        day = parse_xero_date(record.get("Date"))
        if day is not None and start <= day <= end:
            out.append(record)
    return out


def pull_documents(client: XeroClient, store: SnapshotStore, start: date, end: date) -> dict:
    """Every document dated ``start``..``end``, one partition per month."""
    tenant_id = f"xero-{client.tenant_id}"
    rows = []
    for path, key, build in (
        ("Invoices", "Invoices", _invoice_rows),
        ("Payments", "Payments", _payment_rows),
        ("BankTransactions", "BankTransactions", _bank_rows),
        ("PurchaseOrders", "PurchaseOrders", _purchase_order_rows),
        ("ManualJournals", "ManualJournals", _journal_rows),
        ("BankTransfers", "BankTransfers", _transfer_rows),
        ("Overpayments", "Overpayments", _overpayment_rows),
        ("Prepayments", "Prepayments", _prepayment_rows),
        ("BatchPayments", "BatchPayments", _batch_payment_rows),
        ("Quotes", "Quotes", _quote_rows),
    ):
        try:
            if path == "Invoices":  # the one endpoint whose date filter Xero documents
                try:
                    found = list(client.paged(path, key, {
                        "where": f"Date >= DateTime({start.year},{start.month:02d},{start.day:02d})"}))
                except XeroError as exc:
                    if exc.status != 400:
                        raise
                    found = list(client.paged(path, key))
            else:
                found = list(client.paged(path, key))
        except XeroError as exc:
            if exc.status in (400, 403, 404):  # endpoint not available for this organisation
                continue
            raise
        rows += build(_filtered(found, start, end), tenant_id)
    return write_documents(store, tenant_id, "xero", rows, months=_months(start, end))


def _months(start: date, end: date) -> list[str]:
    out = []
    cursor = start.replace(day=1)
    while cursor <= end:
        out.append(f"{cursor:%Y-%m}")
        cursor = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
    return out
