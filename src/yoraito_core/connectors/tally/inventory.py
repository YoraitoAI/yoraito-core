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
import xml.etree.ElementTree as ET
from decimal import Decimal

from .client import TallyClient
from .masters import debit_positive, name_of, parse_date, text, yes

_QUANTITY = re.compile(r"^\s*(-?[\d,]*\.?\d+)\s*(.*)$")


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
