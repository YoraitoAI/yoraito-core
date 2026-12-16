"""Tally vouchers into ``general_ledger`` rows, one per ledger entry.

Tags read (documented for the import format, which Tally's exports share;
https://help.tallysolutions.com/sample-xml/, checked 11 Nov 2026): ``DATE``
(``YYYYMMDD``), ``VOUCHERTYPENAME``, ``VOUCHERNUMBER``, ``NARRATION``,
``ALLLEDGERENTRIES.LIST`` or ``LEDGERENTRIES.LIST`` with ``LEDGERNAME``,
``ISDEEMEDPOSITIVE`` and ``AMOUNT``, and for item invoices
``ALLINVENTORYENTRIES.LIST/ACCOUNTINGALLOCATIONS.LIST``, where the sales or
purchase ledger's share of each item sits. ``GUID``, ``PARTYLEDGERNAME``,
``ISCANCELLED`` and ``ISOPTIONAL`` are read when present; they are Tally's
storage names but are not in that table.

Debit or credit: ``AMOUNT`` is negative for a debit and positive for a credit
(the documented sales voucher debits the party with ``-215476.00`` and the
payment voucher debits Conveyance with ``-12000.00``). ``ISDEEMEDPOSITIVE`` says
which side the entry was keyed on (Yes = debit); the two disagree when an
entry is keyed as a negative on the other side, as discounts are, and then the
sign of ``AMOUNT`` decides, because that is what makes a voucher's entries add
up to zero. Disagreements are counted so they can be checked.

Invoices: whether an exported item invoice lists the sales ledger's share in
its ledger entries or only under the items is not documented. In TallyPrime
7.2's voucher export (17 Nov 2026) it is in ``ALLLEDGERENTRIES.LIST``, next to
the party and tax ledgers, and those entries balance on their own; the same
invoice also carries ``LEDGERENTRIES.LIST`` without that share, so
``ALLLEDGERENTRIES.LIST`` is read first. The items' accounting allocations are
added only when that is what makes the voucher balance. A voucher that still
does not balance is kept and reported.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET  # nosec B405 - Tally responses are parsed only in tally/client.py, which refuses any DOCTYPE or ENTITY declaration first
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .masters import (
    ACCOUNTING_VOUCHER_TYPES,
    ZERO,
    Chart,
    VoucherTypes,
    parse_date,
    parse_tally_amount,
    text,
    yes,
)


@dataclass
class VoucherStats:
    vouchers: int = 0
    cancelled: int = 0
    optional: int = 0
    deleted: int = 0
    non_accounting: Counter = field(default_factory=Counter)
    untraced_types: set = field(default_factory=set)
    unbalanced: list = field(default_factory=list)
    keyed_opposite: int = 0
    unknown_ledgers: set = field(default_factory=set)
    allocations_added: int = 0
    outside_window: int = 0

    def notes(self) -> list[str]:
        out = []
        if self.outside_window:
            out.append(f"TallyPrime returned {self.outside_window} vouchers dated outside the requested month or "
                       "with no date (left out)")
        skipped = []
        if self.cancelled:
            skipped.append(f"{self.cancelled} cancelled")
        if self.optional:
            skipped.append(f"{self.optional} optional")
        if self.deleted:
            skipped.append(f"{self.deleted} deleted")
        if self.non_accounting:
            kinds = ", ".join(f"{n} {k}" for k, n in sorted(self.non_accounting.items()))
            skipped.append(f"{sum(self.non_accounting.values())} that do not post to the books ({kinds})")
        if skipped:
            out.append("Vouchers left out of the general ledger: " + "; ".join(skipped))
        if self.untraced_types:
            out.append("Voucher types that could not be traced to a predefined Tally type, kept as accounting "
                       "vouchers: " + ", ".join(sorted(self.untraced_types)))
        if self.unbalanced:
            sample = ", ".join(self.unbalanced[:5])
            out.append(f"{len(self.unbalanced)} vouchers' ledger entries do not add up to zero (kept as Tally sent "
                       f"them): {sample}")
        if self.keyed_opposite:
            out.append(f"{self.keyed_opposite} ledger entries were keyed on the opposite side with a negative amount "
                       "(ISDEEMEDPOSITIVE disagrees with the sign of AMOUNT); the sign of AMOUNT was used")
        if self.unknown_ledgers:
            out.append("Ledger entries name ledgers missing from Tally's list of ledgers: "
                       + ", ".join(sorted(self.unknown_ledgers)[:10]))
        return out


@dataclass(frozen=True)
class Entry:
    ledger: str
    debit: Decimal             # debit-positive, base currency
    keyed_debit: bool | None   # ISDEEMEDPOSITIVE
    currency: str | None
    rate: Decimal | None
    cost_centre: str | None = None


def _first(voucher: ET.Element, *tags: str) -> list[ET.Element]:
    for tag in tags:
        found = voucher.findall(tag)
        if found:
            return found
    return []


def _entry(elem: ET.Element) -> Entry:
    amount = parse_tally_amount(text(elem, "AMOUNT"))
    centres = {text(allocation, "NAME").strip() for allocation in elem.findall("COSTCENTREALLOCATIONS.LIST")}
    centres = {name for name in centres if name}
    return Entry(ledger=text(elem, "LEDGERNAME"), debit=-amount.base, keyed_debit=yes(text(elem, "ISDEEMEDPOSITIVE")),
                 currency=amount.currency, rate=amount.rate,
                 cost_centre=next(iter(centres)) if len(centres) == 1 else None)


def voucher_entries(voucher: ET.Element, stats: VoucherStats | None = None) -> list[Entry]:
    """The voucher's postings, debit-positive. See the module docstring for invoices."""
    entries = [_entry(e) for e in _first(voucher, "ALLLEDGERENTRIES.LIST", "LEDGERENTRIES.LIST")]
    allocations = [_entry(a) for inv in _first(voucher, "ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST")
                   for a in inv.findall("ACCOUNTINGALLOCATIONS.LIST")]
    total = sum((e.debit for e in entries), ZERO)
    if allocations and total != 0 and total + sum((a.debit for a in allocations), ZERO) == 0:
        entries = entries + allocations
        if stats is not None:
            stats.allocations_added += 1
    return [e for e in entries if e.ledger and e.debit != 0]


def voucher_id(voucher: ET.Element, type_name: str, number: str, day: date) -> str:
    return (text(voucher, "GUID") or (voucher.get("REMOTEID") or "").strip()
            or f"{type_name}/{number or text(voucher, 'MASTERID')}/{day.isoformat()}")


def ledger_rows(vouchers: list[ET.Element], chart: Chart, types: VoucherTypes, tenant_id: str, company_name: str,
                currency: str, start: date, end: date, stats: VoucherStats) -> list[dict]:
    """``general_ledger`` rows for the accounting vouchers dated ``start``..``end``."""
    rows = []
    seen: set[str] = set()
    for voucher in vouchers:
        day = parse_date(text(voucher, "DATE"))
        if day is None or not start <= day <= end:
            stats.outside_window += 1
            continue
        type_name = text(voucher, "VOUCHERTYPENAME") or (voucher.get("VCHTYPE") or "").strip()
        if yes(text(voucher, "ISCANCELLED")):
            stats.cancelled += 1
            continue
        if yes(text(voucher, "ISOPTIONAL")):
            stats.optional += 1
            continue
        if yes(text(voucher, "ISDELETED")):
            stats.deleted += 1
            continue
        base = types.base(type_name)
        if base is None:
            stats.untraced_types.add(type_name or "(blank)")
        elif base not in ACCOUNTING_VOUCHER_TYPES:
            stats.non_accounting[base] += 1
            continue
        number = text(voucher, "VOUCHERNUMBER")
        transaction_id = voucher_id(voucher, type_name, number, day)
        if transaction_id in seen:  # Tally sent the same voucher twice
            continue
        seen.add(transaction_id)
        stats.vouchers += 1
        entries = voucher_entries(voucher, stats)
        if sum((e.debit for e in entries), ZERO) != 0:
            stats.unbalanced.append(f"{type_name} {number} of {day.isoformat()}")
        party_name = text(voucher, "PARTYLEDGERNAME")
        party = chart.get(party_name) if party_name else None
        narration = text(voucher, "NARRATION") or None
        for index, entry in enumerate(entries, start=1):
            account = chart.get(entry.ledger)
            if account is None:
                stats.unknown_ledgers.add(entry.ledger)
            if entry.keyed_debit is not None and entry.keyed_debit != (entry.debit > 0):
                stats.keyed_opposite += 1
            contact = account if account is not None and account.party else party if party and party.party else None
            debit = entry.debit if entry.debit > 0 else ZERO
            credit = -entry.debit if entry.debit < 0 else ZERO
            rows.append({
                "tenant_id": tenant_id, "source_system": "tally", "transaction_id": transaction_id,
                "transaction_type": base or type_name or "Voucher", "line_item_id": f"{transaction_id}:{index}",
                "transaction_date": day, "posting_date": None, "doc_number": number or None,
                "account_id": account.id if account else entry.ledger, "account_code": None,
                "account_name": account.name if account else entry.ledger,
                "account_type": account.primary if account else "Unknown",
                "account_sub_type": account.nearest if account else None,
                "account_classification": account.classification if account else None,
                "debit": debit, "credit": credit, "amount": debit - credit,
                "currency": currency, "transaction_currency": entry.currency or currency,
                "exchange_rate": entry.rate, "entity_name": company_name,
                "contact_type": contact.party if contact else None, "contact_id": contact.id if contact else None,
                "contact_name": contact.name if contact else None,
                "class_id": f"cc:{entry.cost_centre}" if entry.cost_centre else None,
                "class_name": entry.cost_centre, "location_id": None, "location_name": None,
                "memo": narration, "is_adjustment": None, "is_deleted": False, "updated_at": None,
                "source_ref": f"tally:voucher/{transaction_id}#vchtype={type_name}&entry={index}",
            })
    return rows
