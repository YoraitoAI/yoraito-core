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

from yoraito_core.connectors.tally import TallyClient, TallyCompanyNotOpen
from yoraito_core.connectors.tally.client import collection_request, tdl_string
from yoraito_core.connectors.tally.imports import import_request, import_voucher, parse_reply, voucher_from
from yoraito_core.connectors.tally.inventory import batches, godowns, parse_quantity, stock_items, voucher_items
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
# A purchase of one item in two batches, and a journal that adds freight to the same batches: the journal exported both
# ways TallyPrime 7.2 does (inventory entries with the ledger in their accounting allocations, and the same allocation
# under the ledger entry), so only the first is read.
VOUCHERS = envelope(
    '<VOUCHER VCHTYPE="Purchase"><DATE TYPE="Date">20261103</DATE><VOUCHERTYPENAME>Purchase</VOUCHERTYPENAME><VOUCHERNUMBER>P-7</VOUCHERNUMBER>'
    '<PARTYLEDGERNAME TYPE="String">Supplier</PARTYLEDGERNAME>'
    '<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME TYPE="String">Mask Size 5</STOCKITEMNAME><ISDEEMEDPOSITIVE TYPE="Logical">Yes</ISDEEMEDPOSITIVE>'
    '<RATE TYPE="Rate">5.00/NOS</RATE><AMOUNT TYPE="Amount">-500.00</AMOUNT><ACTUALQTY TYPE="Quantity"> 100 NOS</ACTUALQTY>'
    '<BATCHALLOCATIONS.LIST><GODOWNNAME TYPE="String">Bonded</GODOWNNAME><BATCHNAME TYPE="String">B1</BATCHNAME><AMOUNT TYPE="Amount">-200.00</AMOUNT><ACTUALQTY TYPE="Quantity"> 40 NOS</ACTUALQTY></BATCHALLOCATIONS.LIST>'
    '<BATCHALLOCATIONS.LIST><GODOWNNAME TYPE="String">Bonded</GODOWNNAME><BATCHNAME TYPE="String">B2</BATCHNAME><AMOUNT TYPE="Amount">-300.00</AMOUNT><ACTUALQTY TYPE="Quantity"> 60 NOS</ACTUALQTY></BATCHALLOCATIONS.LIST>'
    '<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME TYPE="String">Purchases</LEDGERNAME><AMOUNT TYPE="Amount">-500.00</AMOUNT></ACCOUNTINGALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>'
    '<ALLLEDGERENTRIES.LIST><LEDGERNAME TYPE="String">Supplier</LEDGERNAME><ISDEEMEDPOSITIVE TYPE="Logical">No</ISDEEMEDPOSITIVE><AMOUNT TYPE="Amount">500.00</AMOUNT></ALLLEDGERENTRIES.LIST>'
    '<ALLLEDGERENTRIES.LIST><LEDGERNAME TYPE="String">Purchases</LEDGERNAME><ISDEEMEDPOSITIVE TYPE="Logical">Yes</ISDEEMEDPOSITIVE><AMOUNT TYPE="Amount">-500.00</AMOUNT></ALLLEDGERENTRIES.LIST></VOUCHER>'
    '<VOUCHER VCHTYPE="Journal"><DATE TYPE="Date">20261103</DATE><VOUCHERTYPENAME>Journal</VOUCHERTYPENAME><VOUCHERNUMBER>J-9</VOUCHERNUMBER>'
    '<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME TYPE="String">Mask Size 5</STOCKITEMNAME><RATE TYPE="Rate" /><AMOUNT TYPE="Amount">-50.00</AMOUNT><ACTUALQTY TYPE="Quantity" />'
    '<BATCHALLOCATIONS.LIST><GODOWNNAME TYPE="String">Domestic</GODOWNNAME><BATCHNAME TYPE="String">B1</BATCHNAME><AMOUNT TYPE="Amount">-20.00</AMOUNT><ACTUALQTY TYPE="Quantity" /></BATCHALLOCATIONS.LIST>'
    '<BATCHALLOCATIONS.LIST><GODOWNNAME TYPE="String">Domestic</GODOWNNAME><BATCHNAME TYPE="String">B2</BATCHNAME><AMOUNT TYPE="Amount">-30.00</AMOUNT><ACTUALQTY TYPE="Quantity" /></BATCHALLOCATIONS.LIST>'
    '<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME TYPE="String">Freight on stock</LEDGERNAME><AMOUNT TYPE="Amount">-50.00</AMOUNT></ACCOUNTINGALLOCATIONS.LIST></ALLINVENTORYENTRIES.LIST>'
    '<ALLLEDGERENTRIES.LIST><LEDGERNAME TYPE="String">Freight on stock</LEDGERNAME><ISDEEMEDPOSITIVE TYPE="Logical">Yes</ISDEEMEDPOSITIVE><AMOUNT TYPE="Amount">-50.00</AMOUNT>'
    '<INVENTORYALLOCATIONS.LIST><STOCKITEMNAME TYPE="String">Mask Size 5</STOCKITEMNAME><AMOUNT TYPE="Amount">-50.00</AMOUNT>'
    '<BATCHALLOCATIONS.LIST><BATCHNAME TYPE="String">B1</BATCHNAME><AMOUNT TYPE="Amount">-20.00</AMOUNT></BATCHALLOCATIONS.LIST>'
    '<BATCHALLOCATIONS.LIST><BATCHNAME TYPE="String">B2</BATCHNAME><AMOUNT TYPE="Amount">-30.00</AMOUNT></BATCHALLOCATIONS.LIST></INVENTORYALLOCATIONS.LIST></ALLLEDGERENTRIES.LIST>'
    '<ALLLEDGERENTRIES.LIST><LEDGERNAME TYPE="String">Prepaid freight</LEDGERNAME><ISDEEMEDPOSITIVE TYPE="Logical">No</ISDEEMEDPOSITIVE><AMOUNT TYPE="Amount">50.00</AMOUNT></ALLLEDGERENTRIES.LIST></VOUCHER>'
)
REFUSED = ("<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>0</STATUS></HEADER><BODY><DATA><LINEERROR>Ledger 'Nope' does not exist!</LINEERROR>"
           "<CREATED>0</CREATED><ALTERED>0</ALTERED><ERRORS>1</ERRORS></DATA></BODY></ENVELOPE>")


class Fake:
    def __init__(self, import_reply: str = CREATED, companies: tuple[str, ...] = (COMPANY,)):
        self.requests: list[str] = []
        self.import_reply = import_reply
        self.companies = envelope("".join(f'<COMPANY NAME="{name}"><NAME TYPE="String">{name}</NAME></COMPANY>' for name in companies))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-16-le")
        self.requests.append(body)
        if "<TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE><ID>Vouchers</ID>" in body:
            answer = self.import_reply
        elif "<TYPE>Company</TYPE>" in body:
            answer = self.companies
        elif "<TYPE>Godown</TYPE>" in body:
            answer = GODOWNS
        elif "<TYPE>StockItem</TYPE>" in body:
            answer = ITEMS
        elif "<TYPE>Voucher</TYPE>" in body:
            answer = VOUCHERS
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
    # TallyPrime 7.2 takes the Import form; it answers the older "Import Data" envelope with "Unknown Request".
    assert body.startswith("<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE><ID>Vouchers</ID></HEADER>")
    assert "<DATA><TALLYMESSAGE" in body and "Import Data" not in body
    unknown_request = client(Fake("<RESPONSE>Unknown Request, cannot be processed</RESPONSE>"))
    with pytest.raises(Exception, match="did not take the import request: Unknown Request"):
        import_voucher(unknown_request, voucher)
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
    assert sorted(server.tools) == ["tally_batches", "tally_capabilities", "tally_collection", "tally_companies", "tally_godowns", "tally_import_voucher", "tally_stock_items", "tally_vouchers"]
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
    assert names[0] == "tally_batches" and len(names) == 8


def test_voucher_items_read_stock_items_batches_and_their_ledger():
    purchase, journal = ET.fromstring(VOUCHERS).iter("VOUCHER")
    assert voucher_items(purchase) == [{
        "item": "Mask Size 5", "ledger": "Purchases", "quantity": 100.0, "unit": "NOS", "rate": "5.00/NOS", "amount": 500.0,
        "batches": [{"batch": "B1", "godown": "Bonded", "quantity": 40.0, "amount": 200.0},
                    {"batch": "B2", "godown": "Bonded", "quantity": 60.0, "amount": 300.0}],
    }]
    # Cost added to stock: no quantity, read once although the journal lists it twice.
    assert voucher_items(journal) == [{
        "item": "Mask Size 5", "ledger": "Freight on stock", "quantity": None, "unit": None, "rate": None, "amount": 50.0,
        "batches": [{"batch": "B1", "godown": "Domestic", "quantity": None, "amount": 20.0},
                    {"batch": "B2", "godown": "Domestic", "quantity": None, "amount": 30.0}],
    }]
    # Stock going out takes a negative quantity, as its amount is negative.
    out = ET.fromstring(VOUCHERS.replace("<AMOUNT TYPE=\"Amount\">-200.00</AMOUNT>", "<AMOUNT TYPE=\"Amount\">200.00</AMOUNT>"))
    assert voucher_items(next(out.iter("VOUCHER")))[0]["batches"][0] == {"batch": "B1", "godown": "Bonded", "quantity": -40.0, "amount": -200.0}
    # A journal exported with the allocation under its ledger entry only.
    for entry in list(journal.findall("ALLINVENTORYENTRIES.LIST")):
        journal.remove(entry)
    only_ledger = voucher_items(journal)
    assert only_ledger[0]["ledger"] == "Freight on stock" and [b["amount"] for b in only_ledger[0]["batches"]] == [20.0, 30.0]


def test_import_puts_a_ledger_line_on_stock_items_and_batches():
    voucher = voucher_from({"date": "2026-11-01", "voucher_type": "Journal", "narration": "Freight to stock", "lines": [
        {"ledger": "Freight on stock", "amount": 50, "items": [
            {"item": "Mask Size 5", "amount": 50, "batches": [{"batch": "B1", "godown": "Domestic", "amount": 20}, {"batch": "B2", "godown": "Domestic", "amount": 30}]}]},
        {"ledger": "Prepaid freight", "amount": -50},
    ]})
    body = import_request(COMPANY, voucher)
    assert ("<LEDGERNAME>Freight on stock</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-50.00</AMOUNT>"
            "<INVENTORYALLOCATIONS.LIST><STOCKITEMNAME>Mask Size 5</STOCKITEMNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-50.00</AMOUNT>"
            "<BATCHALLOCATIONS.LIST><GODOWNNAME>Domestic</GODOWNNAME><BATCHNAME>B1</BATCHNAME><AMOUNT>-20.00</AMOUNT></BATCHALLOCATIONS.LIST>"
            "<BATCHALLOCATIONS.LIST><GODOWNNAME>Domestic</GODOWNNAME><BATCHNAME>B2</BATCHNAME><AMOUNT>-30.00</AMOUNT></BATCHALLOCATIONS.LIST>"
            "</INVENTORYALLOCATIONS.LIST></ALLLEDGERENTRIES.LIST>") in body
    assert "<LEDGERNAME>Prepaid freight</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><AMOUNT>50.00</AMOUNT></ALLLEDGERENTRIES.LIST>" in body
    # Goods in, with quantities and a rate.
    goods = voucher_from({"date": "2026-11-01", "voucher_type": "Journal", "lines": [
        {"ledger": "Stock", "amount": 500, "items": [{"item": "Mask Size 5", "amount": 500, "quantity": 100, "unit": "NOS", "rate": 5,
                                                      "batches": [{"batch": "B1", "amount": 200, "quantity": 40}, {"batch": "B2", "amount": 300, "quantity": 60}]}]},
        {"ledger": "Supplier", "amount": -500}]})
    body = import_request(COMPANY, goods)
    assert "<RATE>5/NOS</RATE><AMOUNT>-500.00</AMOUNT><ACTUALQTY> 100 NOS</ACTUALQTY><BILLEDQTY> 100 NOS</BILLEDQTY>" in body
    assert "<BATCHNAME>B1</BATCHNAME><AMOUNT>-200.00</AMOUNT><ACTUALQTY> 40 NOS</ACTUALQTY>" in body
    # Lines without items are written as before.
    assert "<INVENTORYALLOCATIONS.LIST>" not in import_request(COMPANY, voucher_from({"date": "2026-11-01", "voucher_type": "Journal", "lines": [
        {"ledger": "A", "amount": 1}, {"ledger": "B", "amount": -1}]}))


def test_stock_items_are_checked_before_sending():
    def line(items):
        return {"date": "2026-11-01", "voucher_type": "Journal", "lines": [{"ledger": "Freight on stock", "amount": 50, "items": items}, {"ledger": "Prepaid", "amount": -50}]}
    with pytest.raises(ValueError, match="stock items add up to 40"):
        voucher_from(line([{"item": "Mask Size 5", "amount": 40}]))
    with pytest.raises(ValueError, match="batches add up to 45"):
        voucher_from(line([{"item": "Mask Size 5", "amount": 50, "batches": [{"batch": "B1", "amount": 20}, {"batch": "B2", "amount": 25}]}]))
    with pytest.raises(ValueError, match="needs a batch name"):
        voucher_from(line([{"item": "Mask Size 5", "amount": 50, "batches": [{"batch": "", "amount": 50}]}]))
    with pytest.raises(ValueError, match="needs a stock item"):
        voucher_from(line([{"item": " ", "amount": 50}]))
    with pytest.raises(ValueError, match="quantities add up to 90"):
        voucher_from(line([{"item": "Mask Size 5", "amount": 50, "quantity": 100, "batches": [{"batch": "B1", "amount": 50, "quantity": 90}]}]))


def test_vouchers_tool_reads_stock_items_and_capabilities_say_so(tmp_path):
    server = Collect()
    fake = Fake()
    add_tools(server, ToolAudit(tmp_path / "calls.jsonl"), lambda company: client(fake))
    vouchers = server.tools["tally_vouchers"]("2026-11-01", "2026-11-30")["vouchers"]
    assert [v["number"] for v in vouchers] == ["P-7", "J-9"]
    assert vouchers[1]["items"][0]["batches"][1] == {"batch": "B2", "godown": "Domestic", "quantity": None, "amount": 30.0}
    assert "AllInventoryEntries.BatchAllocations.BatchName" in fake.requests[-1]
    assert server.tools["tally_capabilities"]() == {"import_voucher": {"items": True}, "vouchers": {"items": True}}


def test_the_company_has_to_be_open_and_is_found_when_only_typing_differs():
    # A company split by financial year keeps the split dates in its name.
    open_name = "Test Traders - (from 1-Apr-23) - (from 1-Apr-24)"

    def pick(typed: str, companies: tuple[str, ...]) -> str:
        fake = Fake(companies=companies)
        tally = TallyClient(typed, http=httpx.Client(transport=httpx.MockTransport(fake)))
        chosen = tally.select_open_company()
        assert len(fake.requests) == 1 and typed not in fake.requests[0]  # only the list of companies is asked for
        return chosen

    assert pick(open_name, (open_name, "Other")) == open_name
    # Case, doubled and no-break spaces, and an en dash from a word processor.
    assert pick("test traders \u2013 (from 1-Apr-23)  -\u00a0(from 1-Apr-24)", (open_name, "Other")) == open_name
    with pytest.raises(TallyCompanyNotOpen, match=r'"Test Traders" is not open in TallyPrime. Open now: "Test Traders - \(from 1-Apr-23\)'):
        pick("Test Traders", (open_name,))
    with pytest.raises(TallyCompanyNotOpen, match="no company is open"):
        pick("Test Traders", ())
    # Two open companies that differ only in case: neither is guessed.
    with pytest.raises(TallyCompanyNotOpen):
        pick("TEST TRADERS", ("Test Traders", "test traders"))


def test_tools_stop_before_reading_or_posting_to_a_company_that_is_not_open(tmp_path):
    from yoraito_core.mcp import create_server

    fake = Fake(companies=("Someone Else",))
    server = create_server("t", "test")
    add_tools(server, ToolAudit(tmp_path / "a.jsonl"), lambda company: client(fake))
    calls = {"tally_godowns": {}, "tally_stock_items": {}, "tally_batches": {"items": ["Mask Size 5"]},
             "tally_collection": {"object_type": "Ledger", "fields": ["Parent"]},
             "tally_vouchers": {"start": "2026-11-01", "end": "2026-11-30"},
             "tally_import_voucher": {"voucher": {"date": "2026-11-30", "voucher_type": "Journal", "narration": "x",
                                                  "lines": [{"ledger": "A", "amount": 1}, {"ledger": "B", "amount": -1}]}}}
    for name, arguments in calls.items():
        with pytest.raises(Exception, match="is not open in TallyPrime"):
            asyncio.run(server.call_tool(name, arguments))
    assert all("<TYPE>Company</TYPE>" in body for body in fake.requests)
    assert "Someone Else" in str(asyncio.run(server.call_tool("tally_companies", {})))


def test_the_reason_reaches_the_caller_when_tallyprime_is_not_running(tmp_path):
    from yoraito_core.mcp import create_server

    def closed(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    server = create_server("t", "test")
    add_tools(server, ToolAudit(tmp_path / "a.jsonl"),
              lambda company: TallyClient(COMPANY, http=httpx.Client(transport=httpx.MockTransport(closed))))
    for name in ("tally_companies", "tally_godowns"):
        with pytest.raises(Exception, match="Check that TallyPrime is running"):
            asyncio.run(server.call_tool(name, {}))


def test_the_tools_do_not_load_snapshot_storage():
    # The standalone build leaves DuckDB and PyArrow out; importing the tools must not need them.
    import subprocess
    import sys

    code = ("import sys, yoraito_core.connectors.tally.mcp_pack as pack; pack.build_server(object());"
            "print([m for m in ('duckdb', 'pyarrow') if m in sys.modules])")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.stdout.strip() == "[]", done.stderr
    from yoraito_core.connectors.tally import TallyConnector, tenant_id_for  # noqa: F401 - still there when asked for
