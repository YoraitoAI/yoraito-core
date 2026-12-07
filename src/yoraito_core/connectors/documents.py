"""Transaction headers for the normalized ``documents`` table.

Every connector writes the same shape, one row per document (invoice, bill,
payment, credit note, purchase order, journal, bank transaction, ...), so the
same templates and analyses can list them whichever system the books are in.
Amounts are in the company's home currency; the document's own currency and
rate are kept beside them.

Documents are partitioned by month, like the general ledger, so an incremental
sync replaces only the months it reads and leaves older documents alone.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from ..ledger import to_table
from ..money import parse_json_amount
from ..storage import SnapshotStore

ZERO = Decimal(0)


def as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value in (None, ""):
        return None
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        for fmt in ("%d %b %Y", "%d %B %Y", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
    return None


def as_timestamp(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if value in (None, ""):
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def as_amount(value) -> Decimal:
    if value in (None, "") or isinstance(value, bool):
        return ZERO
    try:
        if isinstance(value, Decimal):
            return value
        if isinstance(value, (int, float)):
            return Decimal(str(value))
        return parse_json_amount(value)
    except (InvalidOperation, ValueError):
        return ZERO


def as_rate(value) -> Decimal | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        rate = Decimal(str(value))
    except InvalidOperation:
        return None
    return rate.quantize(Decimal("0.00000001")) if rate.is_finite() and rate else None


def row(
    *,
    tenant_id: str,
    source_system: str,
    document_id: str,
    document_type: str,
    document_date: date,
    source_type: str | None = None,
    document_number: str | None = None,
    due_date: date | None = None,
    contact_id: str | None = None,
    contact_name: str | None = None,
    contact_type: str | None = None,
    status: str | None = None,
    currency: str | None = None,
    exchange_rate: Decimal | None = None,
    total=ZERO,
    amount_paid=None,
    amount_due=None,
    reference: str | None = None,
    memo: str | None = None,
    created_at=None,
    updated_at=None,
    source_ref: str,
) -> dict:
    """One ``documents`` row, with the same defaults and conversions everywhere."""
    return {
        "tenant_id": tenant_id,
        "source_system": source_system,
        "document_id": str(document_id),
        "document_type": document_type,
        "source_type": source_type,
        "document_number": str(document_number) if document_number not in (None, "") else None,
        "document_date": document_date,
        "due_date": due_date if isinstance(due_date, date) else as_date(due_date),
        "contact_id": str(contact_id) if contact_id not in (None, "") else None,
        "contact_name": contact_name or None,
        "contact_type": contact_type,
        "status": status,
        "currency": currency,
        "exchange_rate": as_rate(exchange_rate),
        "total": as_amount(total),
        "amount_paid": None if amount_paid is None else as_amount(amount_paid),
        "amount_due": None if amount_due is None else as_amount(amount_due),
        "reference": reference or None,
        "memo": memo or None,
        "created_at": as_timestamp(created_at),
        "updated_at": as_timestamp(updated_at),
        "source_ref": source_ref,
    }


def write_documents(store: SnapshotStore, tenant_id: str, source_system: str, rows: Iterable[dict],
                    months: Iterable[str] | None = None) -> dict:
    """Write documents by month; empty months in ``months`` replace stale ones.

    ``rows`` come from :func:`row`. ``months`` are ``YYYY-MM`` keys the pull
    covered even when no document was found in one, so a deleted document does
    not survive in an old partition.
    """
    grouped: dict[str, list[dict]] = defaultdict(list)
    for item in rows:
        grouped[f"{item['document_date']:%Y-%m}"].append(item)
    for month in months or ():
        grouped.setdefault(month, [])
    results = {}
    for month in sorted(grouped):
        results[month] = store.write(
            tenant_id, "documents", to_table("documents", grouped[month]),
            {"source_system": source_system, "month": month}, partition=month)
    return results
