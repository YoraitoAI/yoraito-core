"""Inventory from TallyPrime: godowns, stock items and batches with their expiry.

Seen on TallyPrime 7.2 with a real company (19 Nov 2026):

* ``Godown`` and ``StockItem`` collections answer like the other masters. A stock item's aliases (an item code, say)
  are further ``NAME`` entries in its ``LANGUAGENAME.LIST``.
* Batches are a ``Batch`` collection ``CHILDOF`` one stock item: one object per batch and godown, with
  ``CLOSINGBALANCE`` ("80 NOS"), ``CLOSINGVALUE`` (credit-positive: stock in hand is negative), ``EXPIRYPERIOD``
  ("30-Mar-29") and ``MFDON`` ("20250423"). The closing balances of an item's batches add up to the item's own.
* ``CHILDOF`` is evaluated as a formula. An empty one makes TallyPrime show a "Bad formula" box and stop answering
  until it is closed, so items are named only when they exist in the company, one request per item, quoted (see
  :func:`.client.tdl_string`).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # nosec B405 - Tally responses are parsed only in tally/client.py, which refuses any DOCTYPE or ENTITY declaration first
from decimal import Decimal

from .client import TallyClient
from .masters import debit_positive, name_of, parse_date, parse_tally_amount, text, yes

_QUANTITY = re.compile(r"^\s*(-?[\d,]*\.?\d+)\s*(.*)$")


def _batches(elem: ET.Element) -> list[dict]:
    out = []
    for batch in elem.findall("BATCHALLOCATIONS.LIST"):
        name = text(batch, "BATCHNAME")
        quantity, unit = parse_quantity(text(batch, "ACTUALQTY"))
        amount = parse_tally_amount(text(batch, "AMOUNT")).base
        if not name and not amount and not quantity:
            continue
        out.append({"batch": name or None, "godown": text(batch, "GODOWNNAME") or None,
                    "quantity": _signed(quantity, unit, -amount), "amount": float(-amount)})
    return out


def _signed(quantity: Decimal, unit: str, amount: Decimal) -> float | None:
    """A quantity on the side of its amount: TallyPrime writes ``ACTUALQTY`` positive both ways, so stock going out
    (a negative debit-positive amount) is given a negative quantity. None when there is no quantity."""
    if not unit and not quantity:
        return None
    return float(-abs(quantity) if amount < 0 else abs(quantity))


def _item(elem: ET.Element, ledger: str | None) -> dict:
    quantity, unit = parse_quantity(text(elem, "ACTUALQTY"))
    rate = text(elem, "RATE")
    amount = -parse_tally_amount(text(elem, "AMOUNT")).base
    return {
        "item": text(elem, "STOCKITEMNAME"),
        "ledger": ledger,
        "quantity": _signed(quantity, unit, amount),
        "unit": unit or None,
        "rate": rate or None,
        "amount": float(amount),
        "batches": _batches(elem),
    }


def voucher_items(voucher: ET.Element) -> list[dict]:
    """The stock items a voucher moves or adds cost to, each with its ledger, quantity, rate, amount (debit-positive:
    stock coming in, or cost added to it, is positive; quantities take the same sign) and batches (batch, godown,
    quantity, amount).

    An item invoice (a purchase or sales voucher) lists them in ``ALLINVENTORYENTRIES.LIST`` with the ledger in its
    ``ACCOUNTINGALLOCATIONS.LIST``; a journal that adds cost to stock lists them under the ledger entry, in
    ``INVENTORYALLOCATIONS.LIST``. TallyPrime 7.2 exports such a journal both ways, so the ledger entries are read only
    when the voucher has no inventory entries. A stock journal's items have no ledger."""
    out = []
    for entry in voucher.findall("ALLINVENTORYENTRIES.LIST"):
        if not text(entry, "STOCKITEMNAME"):
            continue
        ledger = text(entry.find("ACCOUNTINGALLOCATIONS.LIST"), "LEDGERNAME") or None
        out.append(_item(entry, ledger))
    if out:
        return out
    for line in voucher.findall("ALLLEDGERENTRIES.LIST"):
        for entry in line.findall("INVENTORYALLOCATIONS.LIST"):
            if text(entry, "STOCKITEMNAME"):
                out.append(_item(entry, text(line, "LEDGERNAME") or None))
    return out


def parse_quantity(value: str | None) -> tuple[Decimal, str]:
    """``" 80 NOS"`` as (80, "NOS"); empty as (0, "")."""
    match = _QUANTITY.match(value or "")
    if not match:
        return Decimal(0), ""
    return Decimal(match.group(1).replace(",", "")), match.group(2).strip()


def aliases(elem: ET.Element) -> list[str]:
    """Every name an object is known by after its first (item codes are usually aliases)."""
    names = [found.text.strip() for found in elem.iter("NAME") if found.text and found.text.strip()]
    primary = name_of(elem)
    return [name for name in dict.fromkeys(names) if name != primary]


def godowns(client: TallyClient) -> list[dict]:
    return [
        {"name": name_of(elem), "parent": text(elem, "PARENT").replace("\x04", "").strip() or None,
         "external": yes(text(elem, "ISEXTERNAL"))}
        for elem in client.collection("Godown", ("Name", "Parent", "IsExternal"))
    ]


def stock_items(client: TallyClient) -> list[dict]:
    items = []
    for elem in client.collection("StockItem", ("Name", "Parent", "BaseUnits", "IsBatchWiseOn", "IsPerishableOn",
                                                "ClosingBalance", "ClosingValue")):
        quantity, unit = parse_quantity(text(elem, "CLOSINGBALANCE"))
        items.append({
            "name": name_of(elem),
            "aliases": aliases(elem),
            "group": text(elem, "PARENT").replace("\x04", "").strip() or None,
            "unit": text(elem, "BASEUNITS") or unit or None,
            "batches": yes(text(elem, "ISBATCHWISEON")),
            "expiry": yes(text(elem, "ISPERISHABLEON")),
            "closing_quantity": quantity,
            "closing_value": debit_positive(text(elem, "CLOSINGVALUE")),
        })
    return items


def batches(client: TallyClient, items: list[str], known: list[str] | None = None, in_stock_only: bool = False) -> list[dict]:
    """The batches of each named stock item, per godown. ``known`` is the company's stock item names; an item not in
    it is refused before any request is sent (pass it to skip the lookup)."""
    if not items:
        raise ValueError("name at least one stock item")
    names = set(known if known is not None else (item["name"] for item in stock_items(client)))
    unknown = [item for item in items if item not in names]
    if unknown:
        raise ValueError(f"not stock items in the company: {', '.join(repr(item) for item in unknown[:5])}"
                         f"{' and more' if len(unknown) > 5 else ''}. Use the item's name as TallyPrime shows it.")
    rows = []
    for item in dict.fromkeys(items):
        for elem in client.collection("Batch", ("Name", "Parent", "GodownName", "ClosingBalance", "ClosingValue",
                                                "ExpiryPeriod", "MfdOn"), child_of=item):
            quantity, unit = parse_quantity(text(elem, "CLOSINGBALANCE"))
            if in_stock_only and quantity == 0:
                continue
            expiry = parse_date(text(elem, "EXPIRYPERIOD"))
            made = parse_date(text(elem, "MFDON"))
            rows.append({
                "item": text(elem, "PARENT") or item,
                "batch": name_of(elem),
                "godown": text(elem, "GODOWNNAME") or None,
                "closing_quantity": quantity,
                "unit": unit or None,
                "closing_value": debit_positive(text(elem, "CLOSINGVALUE")),
                "expiry": expiry.isoformat() if expiry else None,
                "manufactured": made.isoformat() if made else None,
            })
    return rows
