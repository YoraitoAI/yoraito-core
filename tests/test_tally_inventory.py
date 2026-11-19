"""Tally inventory reads, voucher import and the tally_* MCP tools, against a fake TallyPrime.

The answers below have the shape TallyPrime 7.2 sent on 19 Nov 2026 (batches per godown, quantities as "80 NOS",
stock values credit-positive, expiry as "30-Mar-29"); the names and numbers are made up.
"""

import asyncio
import json
import re
import xml.etree.ElementTree as ET

import httpx
import pytest

from yoraito_core.connectors.tally import TallyClient
from yoraito_core.connectors.tally.client import collection_request, tdl_string
from yoraito_core.connectors.tally.imports import import_request, import_voucher, parse_reply, voucher_from
from yoraito_core.connectors.tally.inventory import batches, godowns, parse_quantity, stock_items
from yoraito_core.connectors.tally.mcp_pack import add_tools
from yoraito_core.mcp import ToolAudit

COMPANY = "Test Traders"


def envelope(collection: str) -> str:
    return f"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DESC><CMPINFO><STOCKITEM>0</STOCKITEM></CMPINFO></DESC><DATA><COLLECTION>{collection}</COLLECTION></DATA></BODY></ENVELOPE>"


GODOWNS = envelope('<GODOWN NAME="Bonded"><PARENT TYPE="String">&#4; Primary</PARENT><ISEXTERNAL TYPE="Logical">No</ISEXTERNAL></GODOWN>'
                   '<GODOWN NAME="Domestic"><PARENT TYPE="String">&#4; Primary</PARENT><ISEXTERNAL TYPE="Logical">No</ISEXTERNAL></GODOWN>')
ITEMS = envelope(
    '<STOCKITEM NAME="Mask Size 5"><LANGUAGENAME.LIST><NAME.LIST TYPE="String"><NAME>Mask Size 5</NAME><NAME>M-500</NAME></NAME.LIST></LANGUAGENAME.LIST>'
    '<PARENT TYPE="String">Masks</PARENT><BASEUNITS TYPE="String">NOS</BASEUNITS><ISBATCHWISEON TYPE="Logical">Yes</ISBATCHWISEON>'
    '<ISPERISHABLEON TYPE="Logical">Yes</ISPERISHABLEON><CLOSINGBALANCE TYPE="Quantity"> 300 NOS</CLOSINGBALANCE><CLOSINGVALUE TYPE="Amount">-1500.50</CLOSINGVALUE></STOCKITEM>'
    '<STOCKITEM NAME="Trainer (Equipment)"><PARENT TYPE="String">Equipment</PARENT><BASEUNITS TYPE="String">NOS</BASEUNITS>'
    '<ISBATCHWISEON TYPE="Logical">Yes</ISBATCHWISEON><ISPERISHABLEON TYPE="Logical">No</ISPERISHABLEON><CLOSINGBALANCE TYPE="Quantity">0 NOS</CLOSINGBALANCE><CLOSINGVALUE TYPE="Amount"></CLOSINGVALUE></STOCKITEM>'
)
BATCHES = {
    "Mask Size 5": envelope(
        '<BATCH NAME="B1"><MFDON TYPE="Date">20250423</MFDON><PARENT TYPE="String">Mask Size 5</PARENT><GODOWNNAME TYPE="String">Bonded</GODOWNNAME>'
        '<CLOSINGBALANCE TYPE="Quantity"> 80 NOS</CLOSINGBALANCE><CLOSINGVALUE TYPE="Amount">-400.00</CLOSINGVALUE><EXPIRYPERIOD TYPE="Due Date" JD="45769" P="30-Mar-29">30-Mar-29</EXPIRYPERIOD></BATCH>'
        '<BATCH NAME="B2"><PARENT TYPE="String">Mask Size 5</PARENT><GODOWNNAME TYPE="String">Domestic</GODOWNNAME>'
        '<CLOSINGBALANCE TYPE="Quantity"> 220 NOS</CLOSINGBALANCE><CLOSINGVALUE TYPE="Amount">-1100.50</CLOSINGVALUE><EXPIRYPERIOD TYPE="Due Date" P="11-May-29">11-May-29</EXPIRYPERIOD></BATCH>'
        '<BATCH NAME="B0"><PARENT TYPE="String">Mask Size 5</PARENT><GODOWNNAME TYPE="String">Domestic</GODOWNNAME>'
        '<CLOSINGBALANCE TYPE="Quantity">0 NOS</CLOSINGBALANCE><CLOSINGVALUE TYPE="Amount"></CLOSINGVALUE></BATCH>'),
    "Trainer (Equipment)": envelope(
        '<BATCH NAME="Primary Batch"><PARENT TYPE="String">Trainer (Equipment)</PARENT><GODOWNNAME TYPE="String">Domestic</GODOWNNAME>'
        '<CLOSINGBALANCE TYPE="Quantity">0 NOS</CLOSINGBALANCE><CLOSINGVALUE TYPE="Amount"></CLOSINGVALUE></BATCH>'),
}
CREATED = ("<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DATA><IMPORTRESULT><CREATED>1</CREATED>"
           "<ALTERED>0</ALTERED><DELETED>0</DELETED><LASTVCHID>4321</LASTVCHID><LASTMID>0</LASTMID><COMBINED>0</COMBINED>"
           "<IGNORED>0</IGNORED><ERRORS>0</ERRORS><CANCELLED>0</CANCELLED><EXCEPTIONS>0</EXCEPTIONS></IMPORTRESULT></DATA></BODY></ENVELOPE>")
REFUSED = ("<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>0</STATUS></HEADER><BODY><DATA><LINEERROR>Ledger 'Nope' does not exist!</LINEERROR>"
           "<CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>1</ERRORS></DATA></BODY></ENVELOPE>")


class Fake:
    def __init__(self, import_reply: str = CREATED):
        self.requests: list[str] = []
        self.import_reply = import_reply

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-16-le")
        self.requests.append(body)
        if "<TALLYREQUEST>Import Data</TALLYREQUEST>" in body:
            answer = self.import_reply
        elif "<TYPE>Godown</TYPE>" in body:
            answer = GODOWNS
        elif "<TYPE>StockItem</TYPE>" in body:
            answer = ITEMS
        elif "<TYPE>Batch</TYPE>" in body:
            child = re.search(r"<CHILDOF>\"([^\"]+)\"</CHILDOF>", body)
            assert child, "a batch request must name its stock item, quoted"
            answer = BATCHES[child.group(1)]
        else:
            raise AssertionError(f"unexpected request: {body[:200]}")
        return httpx.Response(200, content=answer.encode("utf-16-le"))


def client(fake: Fake) -> TallyClient:
    return TallyClient(COMPANY, http=httpx.Client(transport=httpx.MockTransport(fake)))


def test_tdl_string_quotes_names_and_refuses_what_tally_cannot_take():
    assert tdl_string("Trainer (Equipment)") == '"Trainer (Equipment)"'
    for bad in ("", "  ", 'Size 5"'):
        with pytest.raises(ValueError):
            tdl_string(bad)
    assert '<CHILDOF>"Mask &amp; Co"</CHILDOF>' in collection_request("x", "Batch", ["Name"], COMPANY, child_of="Mask & Co")
    assert "<CHILDOF>" not in collection_request("x", "Godown", ["Name"], COMPANY)


def test_godowns_and_stock_items():
    fake = Fake()
    assert godowns(client(fake)) == [{"name": "Bonded", "parent": "Primary", "external": False}, {"name": "Domestic", "parent": "Primary", "external": False}]
    items = stock_items(client(fake))
    assert items[0] == {"name": "Mask Size 5", "aliases": ["M-500"], "group": "Masks", "unit": "NOS", "batches": True, "expiry": True,
                        "closing_quantity": 300, "closing_value": pytest.approx(1500.50)}
    assert items[1]["closing_value"] == 0 and items[1]["expiry"] is False
    assert parse_quantity(" -5.5 KGS") == (-5.5, "KGS") and parse_quantity("") == (0, "")


def test_batches_one_request_per_known_item_and_unknown_names_never_sent():
    fake = Fake()
    rows = batches(client(fake), ["Mask Size 5", "Trainer (Equipment)", "Mask Size 5"], in_stock_only=True)
    assert [(row["batch"], row["godown"], row["closing_quantity"], float(row["closing_value"]), row["expiry"], row["manufactured"]) for row in rows] == [
        ("B1", "Bonded", 80, 400.0, "2029-03-30", "2025-04-23"),
        ("B2", "Domestic", 220, 1100.5, "2029-05-11", None),
    ]
    assert sum(1 for body in fake.requests if "<TYPE>Batch</TYPE>" in body) == 2  # the repeated name is asked once
    fake = Fake()
    with pytest.raises(ValueError, match="not stock items in the company: 'Nope'"):
        batches(client(fake), ["Nope"])
    assert not any("<TYPE>Batch</TYPE>" in body for body in fake.requests)
    with pytest.raises(ValueError, match="at least one"):
        batches(client(fake), [])


def test_import_posts_an_optional_voucher_and_reads_the_counters():
    voucher = voucher_from({"date": "2026-11-01", "voucher_type": "Journal", "narration": "Landed cost", "reference": "K-1",
                            "lines": [{"ledger": "Stock", "amount": 100.5}, {"ledger": "Freight", "amount": -100.5}]})
    body = import_request(COMPANY, voucher)
    assert "<ISOPTIONAL>Yes</ISOPTIONAL>" in body and "<DATE>20261101</DATE>" in body and "<REFERENCE>K-1</REFERENCE>" in body
    assert "<LEDGERNAME>Stock</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-100.50</AMOUNT>" in body
    assert "<LEDGERNAME>Freight</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><AMOUNT>100.50</AMOUNT>" in body
    result = import_voucher(client(Fake()), voucher)
    assert result == {"confirmed": True, "created": 1, "altered": 0, "voucher_id": "4321", "optional": True,
                      "date": "2026-11-01", "voucher_type": "Journal", "reference": "K-1"}
    with pytest.raises(ValueError, match="Ledger 'Nope' does not exist"):
        import_voucher(client(Fake(REFUSED)), voucher)
    unknown = import_voucher(client(Fake("<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER><BODY><DATA>OK</DATA></BODY></ENVELOPE>")), voucher)
    assert unknown["confirmed"] is False


def test_vouchers_are_checked_before_sending():
    with pytest.raises(ValueError, match="does not balance"):
        voucher_from({"date": "2026-11-01", "voucher_type": "Journal", "lines": [{"ledger": "A", "amount": 10}, {"ledger": "B", "amount": -9}]})
    with pytest.raises(ValueError, match="not a date"):
        voucher_from({"date": "1st Nov", "voucher_type": "Journal", "lines": []})
    assert parse_reply(ET.fromstring(CREATED)).created == 1


class Collect:
    """Stands in for an MCPServer or yoraito-mcp's pack server: keeps the tools by name."""

    def __init__(self):
        self.tools = {}

    def tool(self, name=None, **options):
        def decorate(fn):
            self.tools[name] = fn
            return fn
        return decorate


def test_mcp_tools_use_the_connector(tmp_path):
    server = Collect()
    fake = Fake()
    add_tools(server, ToolAudit(tmp_path / "calls.jsonl"), lambda company: client(fake))
    assert sorted(server.tools) == ["tally_batches", "tally_collection", "tally_companies", "tally_godowns", "tally_import_voucher", "tally_stock_items", "tally_vouchers"]
    assert server.tools["tally_godowns"]()["godowns"][0]["name"] == "Bonded"
    assert len(server.tools["tally_batches"](["Mask Size 5"], in_stock_only=True)["batches"]) == 2
    with pytest.raises(Exception, match="not one of"):
        server.tools["tally_collection"]("Batch", ["Name"])
    posted = server.tools["tally_import_voucher"]({"date": "2026-11-01", "voucher_type": "Journal", "narration": "x",
                                                    "lines": [{"ledger": "A", "amount": 1}, {"ledger": "B", "amount": -1}]})
    assert posted["created"] == 1
    calls = [json.loads(line)["tool"] for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert calls[-1] == "tally_import_voucher"


def test_standalone_server_lists_the_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("YORAITO_HOME", str(tmp_path))
    from yoraito_core.connectors.tally.mcp_pack import build_server
    names = sorted(tool.name for tool in asyncio.run(build_server().list_tools()))
    assert names[0] == "tally_batches" and len(names) == 7
