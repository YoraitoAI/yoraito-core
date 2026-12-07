"""TallyPrime voucher headers into the normalized ``documents`` table.

Tally has no separate document list: a voucher is the document. The same
vouchers that produce the general ledger also produce the header rows here.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
# Tally is a local, user-configured server, not an untrusted web endpoint.
from xml.etree import ElementTree as ET  # nosec B405

from ..documents import row, write_documents
from .masters import Chart, VoucherTypes, parse_date, text, yes
from .vouchers import voucher_entries, voucher_id

TYPES = {
    "Sales": "Invoice", "Purchase": "Bill", "Credit Note": "Credit Note", "Debit Note": "Debit Note",
    "Receipt": "Receipt", "Payment": "Payment", "Contra": "Contra", "Journal": "Journal",
    "Payroll": "Payroll", "Sales Order": "Sales Order", "Purchase Order": "Purchase Order",
}


def document_rows(vouchers: list[ET.Element], chart: Chart, types: VoucherTypes, tenant_id: str,
                  start: date, end: date) -> list[dict]:
    rows = []
    seen: set[str] = set()
    for voucher in vouchers:
        day = parse_date(text(voucher, "DATE"))
        if day is None or not start <= day <= end:
            continue
        if any(yes(text(voucher, tag)) for tag in ("ISCANCELLED", "ISOPTIONAL", "ISDELETED")):
            continue
        type_name = text(voucher, "VOUCHERTYPENAME") or (voucher.get("VCHTYPE") or "").strip()
        base = types.base(type_name)
        if base is None or base in ("Memorandum", "Reversing Journal", "Delivery Note", "Receipt Note",
                                    "Rejections In", "Rejections Out", "Stock Journal", "Physical Stock",
                                    "Material In", "Material Out", "Job Work In Order", "Job Work Out Order",
                                    "Attendance"):
            continue
        number = text(voucher, "VOUCHERNUMBER")
        document_id = voucher_id(voucher, type_name, number, day)
        if document_id in seen:
            continue
        seen.add(document_id)
        entries = voucher_entries(voucher)
        total = sum((e.debit for e in entries if e.debit > 0), Decimal(0))
        party_name = text(voucher, "PARTYLEDGERNAME")
        party = chart.get(party_name) if party_name else None
        rows.append(row(
            tenant_id=tenant_id, source_system="tally", document_id=document_id,
            document_type=TYPES.get(base, base), source_type=type_name or base,
            document_number=number or None, document_date=day,
            contact_id=party.id if party else None, contact_name=party.name if party else None,
            contact_type=party.party if party else None, status="Posted", currency=None,
            total=total, amount_paid=total, reference=number or None,
            memo=text(voucher, "NARRATION") or None,
            source_ref=f"tally:voucher/{document_id}",
        ))
    return rows


def pull_documents(store, tenant_id: str, vouchers: list[ET.Element], chart: Chart, types: VoucherTypes,
                   start: date, end: date) -> tuple:
    rows = document_rows(vouchers, chart, types, tenant_id, start, end)
    return write_documents(store, tenant_id, "tally", rows, months=[f"{start:%Y-%m}"])
