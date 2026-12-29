"""TallyPrime as MCP tools: the ``tally`` pack for yoraito-mcp, and a server of its own (``yoraito-tally-mcp``).

Any tool that needs TallyPrime (YoraitoWork's ``connector.tally.*`` operations, an AI client through yoraito-mcp)
calls these instead of building Tally XML itself, so TallyPrime's quirks are handled once, here.

Settings come from the environment, and each tool may name another company:

* ``YORAITO_TALLY_COMPANY``: the company as TallyPrime shows it (see ``tally_companies``);
* ``YORAITO_TALLY_HOST`` (default 127.0.0.1) and ``YORAITO_TALLY_PORT`` (default 9000).

Needs ``yoraito-core[mcp]``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import date
from typing import Any

from ...mcp import ToolAudit, audited
from .client import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    INVENTORY_FIELDS,
    VOUCHER_FIELDS,
    TallyClient,
    TallyError,
    collection_objects,
    collection_request,
)
from .imports import import_voucher, voucher_from
from .inventory import batches, godowns, stock_items, voucher_items
from .masters import name_of, parse_date, text, yes
from .vouchers import voucher_entries

PRODUCT = "TallyPrime on this computer, read and written through yoraito-core's Tally connector."
WORKFLOW = """\
- tally_companies lists the companies open in TallyPrime; pass one as `company` to the other tools, or set YORAITO_TALLY_COMPANY.
- Inventory: tally_godowns, tally_stock_items (with aliases such as item codes), tally_batches (per godown, with expiry).
- Masters: tally_collection for groups, ledgers, voucher types, units, cost centres, stock groups and categories.
- tally_vouchers reads the vouchers of a period with their ledger lines and stock items (batches and godowns).
- tally_import_voucher posts a voucher, as an optional voucher unless told otherwise. A ledger line may carry stock
  items and batches (cost added to stock). Only call it after the user has approved that exact voucher; read it back
  with tally_vouchers.
- tally_capabilities says what this connector can do, for callers that need a newer feature.
"""

# Masters tally_collection may read. Batches and vouchers have their own tools: a batch needs its stock item, and a
# voucher collection without a period asks TallyPrime for every voucher in the books.
MASTERS = ("Group", "Ledger", "VoucherType", "Unit", "CostCentre", "CostCategory", "Currency", "StockGroup",
           "StockCategory", "StockItem", "Godown")


def _settings_client(company: str | None) -> TallyClient:
    name = (company or os.environ.get("YORAITO_TALLY_COMPANY") or "").strip()
    if not name:
        raise ValueError("Name the TallyPrime company (see tally_companies), or set YORAITO_TALLY_COMPANY.")
    return TallyClient(name, os.environ.get("YORAITO_TALLY_HOST") or DEFAULT_HOST,
                       int(os.environ.get("YORAITO_TALLY_PORT") or DEFAULT_PORT))


def _day(value: str, label: str) -> date:
    day = parse_date(value)
    if day is None:
        raise ValueError(f"{label}: not a date ({value!r}); use YYYY-MM-DD")
    return day


def add_tools(server, audit: ToolAudit, client_for: Callable[[str | None], TallyClient] = _settings_client) -> None:
    """The tally_* tools, on an MCPServer or on yoraito-mcp's shared server."""
    from mcp.types import ToolAnnotations

    read = ToolAnnotations(read_only_hint=True, open_world_hint=False)
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

    def opened(company: str | None) -> TallyClient:
        """The client for a company that is open in TallyPrime; a wrong name stops here, with the open ones listed."""
        client = client_for(company)
        client.select_open_company()
        return client

    @server.tool(name="tally_companies", annotations=read)
    @audited(audit, "tally_companies", (TallyError,))
    def tally_companies() -> dict[str, Any]:
        """The companies open in TallyPrime, with the date their books begin and their currency."""
        client = client_for(os.environ.get("YORAITO_TALLY_COMPANY") or "(any)")
        out = []
        for elem in client.companies():
            books_from = parse_date(text(elem, "BOOKSFROM"))
            out.append({"name": name_of(elem), "books_from": books_from.isoformat() if books_from else None,
                        "currency": text(elem, "CURRENCYNAME") or None})
        return {"companies": out}

    @server.tool(name="tally_godowns", annotations=read)
    @audited(audit, "tally_godowns", (TallyError,))
    def tally_godowns(company: str | None = None) -> dict[str, Any]:
        """The company's godowns (stock locations)."""
        return {"godowns": godowns(opened(company))}

    @server.tool(name="tally_stock_items", annotations=read)
    @audited(audit, "tally_stock_items", (TallyError,))
    def tally_stock_items(company: str | None = None) -> dict[str, Any]:
        """Every stock item: name, aliases (item codes), group, unit, whether it keeps batches and expiry, closing
        quantity and value (value positive for stock in hand)."""
        return {"stock_items": stock_items(opened(company))}

    @server.tool(name="tally_batches", annotations=read)
    @audited(audit, "tally_batches", (TallyError,))
    def tally_batches(items: list[str], company: str | None = None, in_stock_only: bool = False) -> dict[str, Any]:
        """The batches of the named stock items, one row per batch and godown, with closing quantity, value, expiry
        and manufacturing date. Items are named as tally_stock_items shows them; an unknown name is refused before
        TallyPrime is asked."""
        return {"batches": batches(opened(company), items, in_stock_only=in_stock_only)}

    @server.tool(name="tally_collection", annotations=read)
    @audited(audit, "tally_collection", (TallyError,))
    def tally_collection(object_type: str, fields: list[str], company: str | None = None) -> dict[str, Any]:
        """Masters of one type (Group, Ledger, VoucherType, Unit, CostCentre, CostCategory, Currency, StockGroup,
        StockCategory, StockItem, Godown) with the named fields, as TallyPrime writes them (field names upper-case)."""
        if object_type not in MASTERS:
            raise ValueError(f"{object_type!r} is not one of {', '.join(MASTERS)}. Use tally_batches or tally_vouchers for those.")
        clean = [field for field in dict.fromkeys(["Name", *fields]) if field.replace(".", "").isalnum()]
        client = opened(company)
        root = client.post(collection_request(f"Yoraito {object_type}", object_type, clean, client.company), client.company)
        records = []
        for elem in collection_objects(root, object_type):
            record: dict[str, Any] = {"name": name_of(elem)}
            for child in elem:
                if child.tag != "NAME.LIST" and len(child) == 0:
                    record[child.tag] = (child.text or "").replace("\x04", "").strip()
            records.append(record)
        return {"object_type": object_type, "records": records}

    @server.tool(name="tally_vouchers", annotations=read)
    @audited(audit, "tally_vouchers", (TallyError,))
    def tally_vouchers(start: str, end: str, company: str | None = None) -> dict[str, Any]:
        """The vouchers dated start..end (YYYY-MM-DD): type, number, reference, narration, whether optional or
        cancelled, ledger lines (debit-positive) and stock items (item, ledger, quantity, unit, rate, amount
        debit-positive, batches with godown, quantity and amount)."""
        first, last = _day(start, "start"), _day(end, "end")
        if last < first:
            raise ValueError("end is before start")
        out = []
        for elem in opened(company).vouchers(first, last, fields=VOUCHER_FIELDS + INVENTORY_FIELDS):
            day = parse_date(text(elem, "DATE"))
            out.append({
                "date": day.isoformat() if day else None,
                "voucher_type": text(elem, "VOUCHERTYPENAME"),
                "number": text(elem, "VOUCHERNUMBER"),
                "reference": text(elem, "REFERENCE") or None,
                "narration": text(elem, "NARRATION"),
                "party": text(elem, "PARTYLEDGERNAME") or None,
                "guid": text(elem, "GUID") or None,
                "optional": bool(yes(text(elem, "ISOPTIONAL"))),
                "cancelled": bool(yes(text(elem, "ISCANCELLED"))),
                "lines": [{"ledger": entry.ledger, "debit": entry.debit} for entry in voucher_entries(elem)],
                "items": voucher_items(elem),
            })
        return {"vouchers": out}

    @server.tool(name="tally_capabilities", annotations=read)
    @audited(audit, "tally_capabilities", (TallyError,))
    def tally_capabilities() -> dict[str, Any]:
        """What this connector can do, so a caller can refuse a request an older connector would get wrong instead of
        sending it: stock items on imported voucher lines, and stock items on vouchers read."""
        return {"import_voucher": {"items": True}, "vouchers": {"items": True}}

    @server.tool(name="tally_import_voucher", annotations=write)
    @audited(audit, "tally_import_voucher", (TallyError,))
    def tally_import_voucher(voucher: dict[str, Any], company: str | None = None) -> dict[str, Any]:
        """Post one voucher into TallyPrime, as an optional voucher unless `optional` is false. Only after the user
        has approved this exact voucher. voucher: {date (YYYY-MM-DD), voucher_type, narration, reference?,
        party_ledger?, optional?, lines: [{ledger, amount (debit positive, credit negative), narration?, items?}]}.
        items puts a line on stock items: [{item, amount, quantity?, unit?, rate?, batches?: [{batch, amount, godown?,
        quantity?}]}]; they add up to the line, and batches to their item.
        Returns TallyPrime's counters and the voucher id; confirmed false means the reply did not say whether it was
        posted, so read the vouchers back before sending it again."""
        return import_voucher(opened(company), voucher_from(voucher))


def register(server, context) -> None:
    """yoraito-mcp pack ``tally``: the same tools on yoraito-mcp's shared server."""
    add_tools(server, context.audit)


def build_server(audit: ToolAudit | None = None):
    from ...mcp import create_server
    from ...mcp.boundary import server_instructions
    from ...paths import app_dir

    server = create_server("yoraito-tally", server_instructions(PRODUCT, WORKFLOW))
    add_tools(server, audit or ToolAudit(app_dir("tally") / "tool_calls.jsonl"))
    return server


def main() -> None:
    """``yoraito-tally-mcp``: the tally_* tools over stdio, for a client that starts its own servers."""
    from ...mcp import serve_stdio

    serve_stdio(build_server())


if __name__ == "__main__":
    main()
