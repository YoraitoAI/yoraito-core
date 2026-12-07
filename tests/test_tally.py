"""TallyPrime connector against a fake TallyPrime that answers XML in the shapes
Tally's documentation shows (help.tallysolutions.com, checked 11 Nov 2026) and
TallyPrime 7.2 sent for a real company (17 Nov 2026): collections as
``ENVELOPE/BODY/DATA/COLLECTION/<LEDGER NAME=.. RESERVEDNAME=..>`` (Case Study
I) next to counts in ``BODY/DESC/CMPINFO``, vouchers in the import/export
format (sample-xml page) from a ``Voucher`` collection narrowed by a ``$Date``
filter, UTF-16 answers to UTF-16 requests, errors as ``STATUS`` 0 with
``LINEERROR``."""

import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from xml.sax.saxutils import escape, quoteattr

import httpx
import pytest

from yoraito_core.connectors.base import CompanySettings, Connector
from yoraito_core.connectors.tally.client import (
    TallyClient,
    TallyCompanyNotOpen,
    TallyResponseError,
    TallyUnavailable,
    parse,
    sanitize,
)
from yoraito_core.connectors.tally.connector import TallyConnector
from yoraito_core.connectors.tally.masters import Chart, VoucherTypes, group_from, parse_tally_amount
from yoraito_core.connectors.tally.reports import open_items
from yoraito_core.storage import SnapshotStore

COMPANY = "Kumar Traders"
GUID = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
TENANT = f"tally-{GUID}"
AS_OF = date(2026, 10, 31)

# (name, parent, reserved name, nature flags)
GROUPS = [
    ("Capital Account", "", "Capital Account", {}),
    ("Current Assets", "", "Current Assets", {}),
    ("Current Liabilities", "", "Current Liabilities", {}),
    ("Sales Accounts", "", "Sales Accounts", {}),
    ("Purchase Accounts", "", "Purchase Accounts", {}),
    ("Indirect Expenses", "", "Indirect Expenses", {}),
    ("Suspense A/c", "", "Suspense A/c", {}),
    ("Bank Accounts", "Current Assets", "Bank Accounts", {}),
    ("Cash-in-Hand", "Current Assets", "Cash-in-Hand", {}),
    ("Sundry Debtors", "Current Assets", "Sundry Debtors", {}),
    ("Trade Creditors", "Current Liabilities", "Sundry Creditors", {}),  # a renamed predefined group
    ("Duties & Taxes", "Current Liabilities", "Duties & Taxes", {}),
    ("Delhi Debtors", "North Zone Debtors", "", {}),  # listed before its parent
    ("North Zone Debtors", "Sundry Debtors", "", {}),
    ("Office Costs", "Indirect Expenses", "", {}),
    ("Partner Funds", "", "", {"ISREVENUE": "No", "ISDEEMEDPOSITIVE": "No", "AFFECTSGROSSPROFIT": "No"}),
    ("Stock-in-Hand", "Current Assets", "Stock-in-Hand", {}),
]

# (name, parent, opening balance as Tally writes it: credit positive, GSTIN)
LEDGERS = [
    ("Cash", "Cash-in-Hand", "-50000.00", None),
    ("HDFC Bank", "Bank Accounts", "-100000.00", None),
    ("Capital", "Capital Account", "150000.00", None),
    ("Acme Retail", "Delhi Debtors", "", "07AABCA1234A1Z5"),
    ("Supplier Co", "Trade Creditors", "", None),
    ("Sales", "Sales Accounts", "", None),
    ("Purchases", "Purchase Accounts", "", None),
    ("Output GST", "Duties & Taxes", "", None),
    ("Rent", "Office Costs", "", None),
    ("Partner Loan", "Partner Funds", "", None),
    ("Clearing", "Suspense A/c", "", None),
    ("Profit & Loss A/c", "", "", None),
]
LEDGER_GUID = {name: f"{GUID}-{i:08x}" for i, (name, *_) in enumerate(LEDGERS, start=1)}

VOUCHER_TYPES = [("Sales", "Sales", "Sales"), ("Receipt", "Receipt", "Receipt"), ("Payment", "Payment", "Payment"),
                 ("Journal", "Journal", "Journal"), ("Purchase", "Purchase", "Purchase"),
                 ("Sales Order", "Sales Order", "Sales Order"), ("GST Sales", "Sales", "")]


def v(day, number, kind, entries, party="", allocations=(), flags=None, tag="ALLLEDGERENTRIES.LIST", narration=""):
    return {"date": day, "number": number, "type": kind, "entries": entries, "party": party,
            "allocations": list(allocations), "flags": flags or {}, "tag": tag, "narration": narration}


# Entries: (ledger, AMOUNT as Tally writes it, ISDEEMEDPOSITIVE).
VOUCHERS = [
    v("20250610", "S-1", "Sales", [("Acme Retail", "-11800.00", "Yes"), ("Sales", "10000.00", "No"),
                                   ("Output GST", "1800.00", "No")], party="Acme Retail"),
    v("20250701", "R-1", "Receipt", [("HDFC Bank", "-11800.00", "Yes"), ("Acme Retail", "11800.00", "No")],
      party="Acme Retail"),
    v("20250915", "P-1", "Payment", [("Rent", "-2000.00", "Yes"), ("Cash", "2000.00", "No")]),
    v("20251101", "SO-1", "Sales Order", [("Acme Retail", "-5000.00", "Yes"), ("Sales", "5000.00", "No")],
      party="Acme Retail"),
    v("20251205", "J-0", "Journal", [("Rent", "-300.00", "Yes"), ("Cash", "300.00", "No")],
      flags={"ISCANCELLED": "Yes"}),
    v("20260520", "J-1", "Journal", [("HDFC Bank", "-30000.00", "Yes"), ("Partner Loan", "30000.00", "No")]),
    # An item invoice: the sales ledger's share sits under the items, as in Tally's invoice sample.
    v("20260905", "GS-1", "GST Sales", [("Acme Retail", "-23600.00", "Yes"), ("Output GST", "3600.00", "No")],
      party="Acme Retail", allocations=[("Sales", "20000.00", "No")], tag="LEDGERENTRIES.LIST",
      flags={"ISINVOICE": "Yes"}),
    v("20261002", "PU-1", "Purchase", [("Purchases", "-8000.00", "Yes"), ("Supplier Co", "8000.00", "No")],
      party="Supplier Co"),
    v("20261020", "P-2", "Payment", [("Rent", "-500.00", "Yes"), ("Cash", "500.00", "No")],
      narration="Rent for October&#4;\x04"),
    # Keyed on the opposite sides with negative amounts: the sign of AMOUNT decides.
    v("20261025", "J-2", "Journal", [("Rent", "-100.00", "No"), ("Cash", "100.00", "Yes")]),
    v("20261028", "P-3", "Payment", [("Rent", "-999.00", "Yes"), ("Cash", "999.00", "No")],
      flags={"ISOPTIONAL": "Yes"}),
    v("20261103", "S-2", "Sales", [("Acme Retail", "-700.00", "Yes"), ("Sales", "700.00", "No")],
      party="Acme Retail"),
]


def voucher_xml(i, vch):
    entries = "".join(
        f"<{vch['tag']}><LEDGERNAME>{escape(n)}</LEDGERNAME><ISDEEMEDPOSITIVE>{d}</ISDEEMEDPOSITIVE>"
        f"<AMOUNT>{a}</AMOUNT></{vch['tag']}>" for n, a, d in vch["entries"])
    if vch["allocations"]:
        allocations = "".join(
            f"<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>{escape(n)}</LEDGERNAME><ISDEEMEDPOSITIVE>{d}"
            f"</ISDEEMEDPOSITIVE><AMOUNT>{a}</AMOUNT></ACCOUNTINGALLOCATIONS.LIST>" for n, a, d in vch["allocations"])
        entries += (f"<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>Widget</STOCKITEMNAME><ISDEEMEDPOSITIVE>No"
                    f"</ISDEEMEDPOSITIVE><AMOUNT>20000.00</AMOUNT>{allocations}</ALLINVENTORYENTRIES.LIST>")
    flags = "".join(f"<{k}>{val}</{k}>" for k, val in vch["flags"].items())
    return (f'<VOUCHER VCHTYPE={quoteattr(vch["type"])} ACTION="Create"><DATE>{vch["date"]}</DATE>'
            f"<GUID>{GUID}-v{i:04d}</GUID><VOUCHERTYPENAME>{escape(vch['type'])}</VOUCHERTYPENAME>"
            f"<VOUCHERNUMBER>{vch['number']}</VOUCHERNUMBER><PARTYLEDGERNAME>{escape(vch['party'])}"
            f"</PARTYLEDGERNAME><NARRATION>{vch['narration']}</NARRATION>{flags}"
            f"<UDF:SOURCE.LIST><UDF:SOURCE>till</UDF:SOURCE></UDF:SOURCE.LIST>{entries}</VOUCHER>")


def counts(vch):
    return vch["type"] != "Sales Order" and "ISCANCELLED" not in vch["flags"] and "ISOPTIONAL" not in vch["flags"]


def envelope(data, status="1"):
    # TallyPrime puts counts named after object types in DESC/CMPINFO; they are not objects.
    return (f"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>{status}</STATUS></HEADER><BODY><DESC><CMPINFO>"
            f"<COMPANY>0</COMPANY><LEDGER>0</LEDGER><VOUCHER>0</VOUCHER></CMPINFO></DESC>"
            f"<DATA>{data}</DATA></BODY></ENVELOPE>")


MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov",
                                      "Dec"), start=1)}
FILTER = re.compile(r'^\$Date >= \$\$Date:"(\d+)-(\w+)-(\d{4})" AND \$Date < \$\$Date:"(\d+)-(\w+)-(\d{4})"$')


def filter_bounds(formula):
    """(lower, upper) as YYYYMMDD from the voucher filter the client sends."""
    found = FILTER.match(formula or "")
    assert found, formula
    d1, m1, y1, d2, m2, y2 = found.groups()
    return f"{y1}{MONTHS[m1]:02d}{int(d1):02d}", f"{y2}{MONTHS[m2]:02d}{int(d2):02d}"


def day_before(yyyymmdd):
    return f"{date(int(yyyymmdd[:4]), int(yyyymmdd[4:6]), int(yyyymmdd[6:])) - timedelta(days=1):%Y%m%d}"


class FakeTally:
    """Answers TallyPrime's XML interface for one open company; records each request."""

    def __init__(self):
        self.requests = []      # (kind, id or object type, static variables)
        self.fail_next = []     # responses (or exceptions) to give before the normal answer
        self.encoding = "utf-8"
        self.company_guid = GUID
        self.starting_from = "20250401"
        self.open_companies = [COMPANY, "Sharma & Sons"]
        self.openings = {name: opening for name, _, opening, _ in LEDGERS}
        self.closing_override = {}
        self.ignore_dates = False     # answer voucher requests with every voucher, as if the filter did nothing
        self.extra_vouchers = ""      # raw XML added to every voucher answer
        self.extra_ledgers = []       # (name, parent, opening, GSTIN) after LEDGERS
        self.stock = []               # (YYYYMMDD, value as Tally writes it): the stock from that day on
        self.encodings = []           # each request's charset
        self.filters = []             # each voucher request's (SVFROMDATE, SVTODATE, filter lower, filter upper)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        charset = request.headers.get("content-type", "").rpartition("charset=")[2].lower()
        self.encodings.append(charset)
        self.reply_utf16 = charset == "utf-16"
        root = ET.fromstring(request.content.decode("utf-16-le" if self.reply_utf16 else "utf-8"))
        kind = root.findtext("HEADER/TYPE").lower()
        static = {c.tag.upper(): (c.text or "").strip() for c in root.find("BODY/DESC/STATICVARIABLES")}
        what = root.findtext("BODY/DESC/TDL/TDLMESSAGE/COLLECTION/TYPE") if kind == "collection" \
            else root.findtext("HEADER/ID")
        self.requests.append((kind, what, static))
        if what == "Voucher":
            assert "*" not in root.findtext("BODY/DESC/TDL/TDLMESSAGE/COLLECTION/FETCH")
            lower, upper = filter_bounds(root.findtext("BODY/DESC/TDL/TDLMESSAGE/SYSTEM"))
            self.filters.append((static.get("SVFROMDATE"), static.get("SVTODATE"), lower, upper))
        if self.fail_next:
            failure = self.fail_next.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        assert static["SVEXPORTFORMAT"] == "$$SysName:XML"
        if what != "Company" and static.get("SVCURRENTCOMPANY") != COMPANY:
            return self.respond(envelope(f"<LINEERROR>Could not set 'SVCurrentCompany' to "
                                         f"'{escape(static.get('SVCURRENTCOMPANY', ''))}'</LINEERROR>", status="0"))
        if kind == "collection":
            return self.respond(envelope("<COLLECTION>" + getattr(self, f"objects_{what.lower()}")(static)
                                         + "</COLLECTION>"))
        return self.respond(envelope("<LINEERROR>Unknown Request, cannot be processed</LINEERROR>", status="0"))

    def respond(self, body: str) -> httpx.Response:
        if self.encoding == "utf-16":
            return httpx.Response(200, content=body.encode("utf-16"))  # with a byte-order mark
        if self.reply_utf16:  # as TallyPrime 7.2 answers a UTF-16 request: UTF-16, no byte-order mark
            return httpx.Response(200, content=body.encode("utf-16-le"))
        return httpx.Response(200, content=body.encode("utf-8").replace("₹".encode("utf-8"), b"?"))

    def objects_voucher(self, static):
        lower, upper = self.filters[-1][2:]
        chosen = "".join(voucher_xml(i, vch) for i, vch in enumerate(VOUCHERS)
                         if self.ignore_dates or lower <= vch["date"] < upper)
        return chosen + self.extra_vouchers

    def stock_at(self, yyyymmdd):
        value = "0.00"
        for day, amount in self.stock:
            if day <= yyyymmdd:
                value = amount
        return value

    def objects_company(self, static):
        out = []
        for name in self.open_companies:
            guid = f"<GUID TYPE=\"String\">{self.company_guid}</GUID>" if name == COMPANY and self.company_guid else ""
            out.append(f'<COMPANY NAME={quoteattr(name)} RESERVEDNAME="">{guid}'
                       f'<BOOKSFROM TYPE="Date">20250401</BOOKSFROM>'
                       f'<STARTINGFROM TYPE="Date">{self.starting_from}</STARTINGFROM>'
                       f'<CURRENCYNAME TYPE="String">₹</CURRENCYNAME></COMPANY>')
        return "".join(out)

    def objects_currency(self, static):
        return '<CURRENCY NAME="₹" RESERVEDNAME=""></CURRENCY>'

    def objects_group(self, static):
        out = []
        for i, (name, parent, reserved, flags) in enumerate(GROUPS, start=1):
            extra = "".join(f"<{k} TYPE=\"Logical\">{val}</{k}>" for k, val in flags.items())
            out.append(f"<GROUP NAME={quoteattr(name)} RESERVEDNAME={quoteattr(reserved)}>"
                       f"<PARENT TYPE=\"String\">{escape(parent)}</PARENT><GUID TYPE=\"String\">{GUID}-g{i:04d}</GUID>"
                       f"{extra}</GROUP>")
        return "".join(out)

    def objects_ledger(self, static):
        to = static.get("SVTODATE", "99991231")
        out = []
        for name, parent, opening, gstin in LEDGERS + self.extra_ledgers:
            opening = self.openings.get(name, opening)
            closing = Decimal(opening or 0) + sum(
                (Decimal(a) for vch in VOUCHERS if counts(vch) and vch["date"] <= to
                 for n, a, _ in vch["entries"] + vch["allocations"] if n == name), Decimal(0))
            closing = self.closing_override.get(name, f"{closing:.2f}")
            reserved = "Profit &amp; Loss A/c" if name == "Profit & Loss A/c" else ""
            out.append(f"<LEDGER NAME={quoteattr(name)} RESERVEDNAME=\"{reserved}\">"
                       f"<PARENT TYPE=\"String\">{escape(parent)}</PARENT>"
                       f"<GUID TYPE=\"String\">{LEDGER_GUID.get(name, f'{GUID}-x{len(out):04d}')}</GUID>"
                       f"<OPENINGBALANCE TYPE=\"Amount\">{opening}</OPENINGBALANCE>"
                       f"<CLOSINGBALANCE TYPE=\"Amount\">{closing}</CLOSINGBALANCE>"
                       + (f"<PARTYGSTIN TYPE=\"String\">{gstin}</PARTYGSTIN>" if gstin else "")
                       + f"<LANGUAGENAME.LIST><NAME.LIST TYPE=\"String\"><NAME>{escape(name)}</NAME></NAME.LIST>"
                       f"<LANGUAGEID TYPE=\"Number\"> 1033</LANGUAGEID></LANGUAGENAME.LIST></LEDGER>")
        return "".join(out)

    def objects_vouchertype(self, static):
        return "".join(f"<VOUCHERTYPE NAME={quoteattr(n)} RESERVEDNAME={quoteattr(r)}><PARENT>{escape(p)}</PARENT>"
                       f"</VOUCHERTYPE>" for n, p, r in VOUCHER_TYPES)

    def objects_stockitem(self, static):
        values = ""
        if self.stock and "SVFROMDATE" in static:  # the stock's value: before the period, and at its end
            values = (f'<OPENINGVALUE TYPE="Amount">{self.stock_at(day_before(static["SVFROMDATE"]))}</OPENINGVALUE>'
                      f'<CLOSINGVALUE TYPE="Amount">{self.stock_at(static["SVTODATE"])}</CLOSINGVALUE>')
        return (f'<STOCKITEM NAME="Widget" RESERVEDNAME=""><PARENT/><GUID>{GUID}-s0001</GUID>'
                f"<BASEUNITS>nos</BASEUNITS>{values}</STOCKITEM>")

    def stock_requests(self):
        return [(s["SVFROMDATE"], s["SVTODATE"]) for kind, what, s in self.requests
                if what == "StockItem" and "SVFROMDATE" in s]


@pytest.fixture
def fake():
    return FakeTally()


@pytest.fixture
def client(fake):
    return TallyClient(COMPANY, http=httpx.Client(transport=httpx.MockTransport(fake)))


@pytest.fixture
def connector(client):
    return TallyConnector(client)


@pytest.fixture
def store(tmp_path):
    return SnapshotStore(tmp_path / "storage")


def rows(store, sql, params=None):
    return store.sql(TENANT, sql, params).to_pylist()


def cell(store, report, label, column):
    found = rows(store, "SELECT value_amount FROM report_cells WHERE report_name = ? AND row_label = ? "
                        "AND column_title = ?", [report, label, column])
    assert len(found) == 1, (report, label, column, found)
    return found[0]["value_amount"]


# -- client -----------------------------------------------------------------------------------


def test_vouchers_come_from_a_collection_filtered_by_whole_months(fake, client):
    found = client.vouchers(date(2026, 9, 1), date(2026, 9, 30), period_start=date(2025, 4, 1))
    kind, what, static = fake.requests[-1]
    assert (kind, what) == ("collection", "Voucher")
    assert static["SVCURRENTCOMPANY"] == COMPANY
    # The period runs from the books' beginning; the filter picks the month with 1sts of a month only,
    # the days TallyPrime's Educational mode accepts.
    assert fake.filters[-1] == ("20250401", "20260930", "20260901", "20261001")
    assert [v.findtext("VOUCHERNUMBER") for v in found] == ["GS-1"]


def test_vouchers_for_part_of_a_month_are_trimmed_by_the_client(fake, client):
    found = client.vouchers(date(2026, 10, 1), date(2026, 10, 20), period_start=date(2025, 4, 15))
    assert fake.filters[-1] == ("20250401", "20261031", "20261001", "20261101")
    assert [v.findtext("VOUCHERNUMBER") for v in found] == ["PU-1", "P-2"]


def test_requests_are_utf16_so_names_outside_ascii_survive(fake, connector):
    fake.extra_ledgers = [("Café ₹ Advances", "Current Assets", "", None)]
    assert connector.chart(AS_OF).get("Café ₹ Advances").name == "Café ₹ Advances"
    assert set(fake.encodings) == {"utf-16"}


def test_a_utf8_answer_loses_the_rupee_sign(fake):
    """What TallyPrime does with a UTF-8 request, and why the client sends UTF-16."""
    raw = httpx.Client(transport=httpx.MockTransport(fake)).post(
        "http://localhost:9000", headers={"Content-Type": "text/xml;charset=utf-8"},
        content=b'<ENVELOPE><HEADER><TYPE>Collection</TYPE></HEADER><BODY><DESC><STATICVARIABLES>'
                b'<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT></STATICVARIABLES><TDL><TDLMESSAGE>'
                b'<COLLECTION><TYPE>Company</TYPE></COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>')
    assert b"<CURRENCYNAME TYPE=\"String\">?</CURRENCYNAME>" in raw.content


def test_tally_not_running():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    client = TallyClient(COMPANY, port=9001, http=httpx.Client(transport=httpx.MockTransport(refuse)))
    with pytest.raises(TallyUnavailable, match=r"localhost:9001.*TallyPrime is running"):
        client.companies()


def test_timeout_says_tally_is_busy(fake, client):
    fake.fail_next = [httpx.ReadTimeout("slow")]
    with pytest.raises(TallyUnavailable, match="did not answer within"):
        client.companies()


def test_something_else_on_the_port(fake, client):
    fake.fail_next = [httpx.Response(404, text="<html>Not Found</html>")]
    with pytest.raises(TallyResponseError, match="HTTP 404"):
        client.companies()
    fake.fail_next = [httpx.Response(200, text="<html><body>router login</body></html>")]
    with pytest.raises(TallyResponseError, match="ENVELOPE"):
        client.companies()


def test_bad_xml_is_a_clear_error(fake, client):
    fake.fail_next = [httpx.Response(200, text="<ENVELOPE><BODY><DATA>")]
    with pytest.raises(TallyResponseError, match="not valid XML"):
        client.companies()
    fake.fail_next = [httpx.Response(200, text="")]
    with pytest.raises(TallyResponseError, match="empty"):
        client.companies()


def test_invalid_characters_are_stripped_before_parsing():
    raw = "<ENVELOPE><NARRATION>Paid&#4; in cash\x04 &#x1F;&#9;ok &amp; done</NARRATION><UDF:X>1</UDF:X></ENVELOPE>"
    root = parse(raw.encode("utf-8"))
    assert root.findtext("NARRATION") == "Paid in cash \tok & done"
    assert root.findtext("UDF.X") == "1"
    assert sanitize("Profit & Loss A/c") == "Profit &amp; Loss A/c"


def test_utf16_responses_are_read(fake, connector):
    fake.encoding = "utf-16"
    assert connector.company()["name"] == COMPANY


def test_refusal_is_raised(fake, client):
    fake.fail_next = [httpx.Response(200, text=envelope("<LINEERROR>Unknown Request</LINEERROR>", status="0"))]
    with pytest.raises(TallyResponseError, match="Unknown Request"):
        client.collection("Ledger", ("Name",))


def test_line_error_about_the_company_means_it_is_not_open(fake):
    client = TallyClient("Gupta Steel", http=httpx.Client(transport=httpx.MockTransport(fake)))
    with pytest.raises(TallyCompanyNotOpen, match="Gupta Steel"):
        client.collection("Ledger", ("Name",))


def test_client_checks_its_settings():
    with pytest.raises(ValueError):
        TallyClient("")
    with pytest.raises(ValueError):
        TallyClient(COMPANY, host="localhost/evil")
    with pytest.raises(ValueError):
        TallyClient(COMPANY, port=70000)
    assert TallyClient(COMPANY, host="192.168.1.20", port=9010).base_url == "http://192.168.1.20:9010"


# -- company and settings -----------------------------------------------------------------------


def test_meets_the_connector_interface(connector):
    assert isinstance(connector, Connector)
    assert connector.provider == "tally" and connector.account_id == GUID and connector.tenant_id == TENANT


def test_company_settings_and_financial_year(connector):
    settings = connector.company_settings()
    assert isinstance(settings, CompanySettings)
    assert settings.name == COMPANY and settings.home_currency == "INR" and settings.multicurrency is False
    assert not any("ISO code" in n for n in connector.notes)  # CURRENCYNAME ₹ arrived intact
    assert settings.fiscal_year_start_month == 4
    assert settings.books_from == date(2025, 4, 1) and settings.financial_year_from == date(2025, 4, 1)
    assert settings.company_guid == GUID


def test_financial_year_from_tally_and_currency_override(fake, client):
    fake.starting_from = "20260101"
    settings = TallyConnector(client, currency="usd").company_settings()
    assert settings.fiscal_year_start_month == 1 and settings.home_currency == "USD"


def test_company_not_open(fake):
    client = TallyClient("Gupta Steel", http=httpx.Client(transport=httpx.MockTransport(fake)))
    with pytest.raises(TallyCompanyNotOpen, match=r"'Gupta Steel' is not open.*Kumar Traders, Sharma & Sons"):
        TallyConnector(client).company_settings()
    fake.open_companies = []
    with pytest.raises(TallyCompanyNotOpen, match="No company is open"):
        TallyConnector(client).company_settings()


def test_company_name_matches_without_case(fake):
    client = TallyClient("kumar  traders", http=httpx.Client(transport=httpx.MockTransport(fake)))
    assert TallyConnector(client).company()["name"] == COMPANY


def test_tenant_falls_back_to_a_name_slug_without_a_guid(fake, connector):
    fake.company_guid = None
    assert connector.tenant_id == "tally-kumar-traders"
    assert any("slug" in n for n in connector.notes)
    assert TallyConnector(connector.client, company_id=GUID).tenant_id == TENANT


# -- groups and classification ------------------------------------------------------------------


def test_groups_classify_through_nested_user_groups(connector):
    chart = connector.chart(AS_OF)
    acme = chart.get("Acme Retail")
    assert (acme.classification, acme.primary, acme.nearest, acme.party) == \
        ("Asset", "Current Assets", "Sundry Debtors", "Customer")
    assert acme.gstin == "07AABCA1234A1Z5" and acme.id == LEDGER_GUID["Acme Retail"]
    supplier = chart.get("Supplier Co")  # under "Trade Creditors", Tally's renamed Sundry Creditors
    assert (supplier.classification, supplier.party) == ("Liability", "Vendor")
    rent = chart.get("Rent")
    assert (rent.classification, rent.pnl_section, rent.primary) == ("Expense", "Expenses", "Indirect Expenses")
    assert (chart.get("Sales").classification, chart.get("Sales").pnl_section) == ("Revenue", "Income")
    assert chart.get("Purchases").pnl_section == "Cost of Goods Sold"
    assert chart.get("Capital").classification == "Equity"
    assert chart.get("Output GST").classification == "Liability"
    loan = chart.get("Partner Loan")  # a user primary group: from its nature
    assert (loan.classification, loan.primary) == ("Liability", "Partner Funds")
    assert chart.get("Clearing").classification == "Liability"  # Suspense A/c without nature flags
    pnl = chart.get("Profit & Loss A/c")
    assert pnl.classification == "Equity" and pnl.is_profit_and_loss
    assert chart.get("Cash").opening == Decimal(50000) and chart.get("Capital").opening == Decimal(-150000)


def group(name, parent="", reserved="", **flags):
    attrs = "".join(f"<{k.upper()}>{val}</{k.upper()}>" for k, val in flags.items())
    return group_from(ET.fromstring(f"<GROUP NAME={quoteattr(name)} RESERVEDNAME={quoteattr(reserved)}>"
                                    f"<PARENT>{escape(parent)}</PARENT>{attrs}</GROUP>"))


def test_user_primary_groups_and_suspense_follow_their_nature():
    chart = Chart([group("Job Income", isrevenue="Yes", isdeemedpositive="No", affectsgrossprofit="Yes"),
                   group("Site Costs", isrevenue="Yes", isdeemedpositive="Yes", affectsgrossprofit="No"),
                   group("Suspense A/c", reserved="Suspense A/c", isrevenue="No", isdeemedpositive="Yes"),
                   group("Branch/Divisions", reserved=""),
                   group("Cash-in-hand", "Current Assets"), group("Current Assets")], [])
    assert chart.place("Job Income")["classification"] == "Revenue"
    assert chart.place("Job Income")["pnl_section"] == "Income"
    assert (chart.place("Site Costs")["classification"], chart.place("Site Costs")["pnl_section"]) == \
        ("Expense", "Expenses")
    assert chart.place("Suspense A/c")["classification"] == "Asset"
    assert chart.place("Branch/Divisions")["classification"] == "Liability"  # spacing differs from "Branch / Divisions"
    assert chart.place("Cash-in-hand")["classification"] == "Asset"
    assert chart.place("Nowhere")["classification"] is None


def test_voucher_types_trace_to_predefined_types():
    def vt(name, parent, reserved=""):
        return ET.fromstring(f"<VOUCHERTYPE NAME={quoteattr(name)} RESERVEDNAME={quoteattr(reserved)}>"
                             f"<PARENT>{escape(parent)}</PARENT></VOUCHERTYPE>")

    types = VoucherTypes([vt("Sales", "Sales", "Sales"), vt("GST Sales", "Sales"), vt("Export Sales", "GST Sales"),
                          vt("Tax Invoice", "", "Sales"), vt("Orders", "Sales Order"), vt("Loop", "Loop2"),
                          vt("Loop2", "Loop")])
    assert types.base("Export Sales") == "Sales" and types.base("Tax Invoice") == "Sales"
    assert types.base("Orders") == "Sales Order" and types.base("Credit Note") == "Credit Note"
    assert types.base("Loop") is None and types.base("Unheard Of") is None


def test_amounts_as_tally_writes_them():
    assert parse_tally_amount("-215476.00").base == Decimal("-215476.00")
    assert parse_tally_amount("1,29,377.00").base == Decimal("129377.00")
    assert parse_tally_amount("").base == 0
    fx = parse_tally_amount("-$100.00 @ ₹ 83.00/$ = -₹ 8300.00")
    assert (fx.base, fx.foreign, fx.currency, fx.rate) == (Decimal("-8300"), Decimal("-100"), "$", Decimal("83"))


# -- general ledger -----------------------------------------------------------------------------


def test_general_ledger_signs_and_skipped_vouchers(fake, connector, store):
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert "Accrual.2025-04" in result["general_ledger"]  # full history from the books' beginning
    assert "Accrual.2026-11" not in result["general_ledger"]
    assert len(fake.filters) == 19  # one request a month, April 2025 to October 2026
    lines = rows(store, "SELECT * FROM general_ledger ORDER BY transaction_date, line_item_id")
    assert len(lines) == 18
    assert sum(r["debit"] for r in lines) == sum(r["credit"] for r in lines) == Decimal(87800)
    assert {r["doc_number"] for r in lines} == {"S-1", "R-1", "P-1", "J-1", "GS-1", "PU-1", "P-2", "J-2"}

    invoice = {r["account_name"]: r for r in lines if r["doc_number"] == "GS-1"}
    assert invoice["Acme Retail"]["debit"] == Decimal(23600)
    assert invoice["Sales"]["credit"] == Decimal(20000)  # from the item's accounting allocation
    assert invoice["Output GST"]["credit"] == Decimal(3600)
    assert invoice["Sales"]["transaction_type"] == "Sales"  # "GST Sales" traced to its predefined type
    assert invoice["Sales"]["contact_name"] == "Acme Retail" and invoice["Sales"]["contact_type"] == "Customer"
    assert invoice["Acme Retail"]["account_id"] == LEDGER_GUID["Acme Retail"]
    assert invoice["Acme Retail"]["account_classification"] == "Asset"
    assert invoice["Acme Retail"]["account_type"] == "Current Assets"

    journal = {r["account_name"]: r for r in lines if r["doc_number"] == "J-2"}
    assert journal["Rent"]["debit"] == Decimal(100) and journal["Cash"]["credit"] == Decimal(100)
    payment = [r for r in lines if r["doc_number"] == "P-2"][0]
    assert payment["memo"] == "Rent for October"
    assert all(r["currency"] == "INR" and r["source_system"] == "tally" for r in lines)

    documents = rows(store, "SELECT * FROM documents ORDER BY document_date, document_number")
    assert {r["document_number"] for r in documents} == {"S-1", "R-1", "P-1", "J-1", "GS-1", "PU-1", "P-2", "J-2",
                                                        "SO-1"}
    assert {r["document_type"] for r in documents} >= {"Invoice", "Bill", "Receipt", "Payment", "Journal"}
    assert all(r["status"] == "Posted" and r["source_system"] == "tally" for r in documents)

    notes = " | ".join(result["notes"])
    assert "1 cancelled" in notes and "1 optional" in notes and "1 Sales Order" in notes
    assert "2 ledger entries were keyed on the opposite side" in notes
    assert "no date" not in notes  # CMPINFO's <VOUCHER>0</VOUCHER> count is not a voucher


def test_vouchers_outside_the_requested_month_are_left_out(fake, connector, store):
    fake.ignore_dates = True  # as if TallyPrime ignored the filter and sent every voucher each time
    fake.extra_vouchers = "<VOUCHER><VOUCHERTYPENAME>Journal</VOUCHERTYPENAME></VOUCHER>"  # and one without a date
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    lines = rows(store, "SELECT debit FROM general_ledger")
    assert len(lines) == 18 and sum(r["debit"] for r in lines) == Decimal(87800)  # each voucher once, in its month
    assert any("19 vouchers dated outside the requested month or with no date" in n for n in result["notes"])


def test_trial_balance_balances_with_earlier_years_in_retained_earnings(connector, store):
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    tb = {r["account_name"]: r for r in rows(store, "SELECT * FROM trial_balance")}
    net = {name: r["debit"] - r["credit"] for name, r in tb.items()}
    assert net == {"Cash": 47400, "HDFC Bank": 141800, "Acme Retail": 23600, "Supplier Co": -8000,
                   "Capital": -150000, "Partner Loan": -30000, "Output GST": -5400, "Sales": -20000,
                   "Purchases": 8000, "Rent": 600, "Retained Earnings (earlier years' profit)": -8000}
    assert sum(r["debit"] for r in tb.values()) == sum(r["credit"] for r in tb.values()) == Decimal(221400)
    assert tb["Sales"]["classification"] == "Revenue" and tb["Capital"]["account_type"] == "Capital Account"
    assert tb["Retained Earnings (earlier years' profit)"]["classification"] == "Equity"
    assert not any("Closing balances" in n for n in result["notes"])  # Tally's own balances agree


def test_closing_balance_mismatch_is_noted(fake, connector, store):
    fake.closing_override["HDFC Bank"] = "-141000.00"
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    note = next(n for n in result["notes"] if "Closing balances" in n)
    assert "HDFC Bank (Tally 141,000.00 Dr, computed 141,800.00 Dr)" in note


def test_unbalanced_openings_get_a_difference_row(fake, connector, store):
    fake.openings["Capital"] = "160000.00"  # credits exceed debits, as when opening stock is valued from inventory
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    tb = rows(store, "SELECT * FROM trial_balance")
    assert sum(r["debit"] for r in tb) == sum(r["credit"] for r in tb)
    diff = [r for r in tb if r["account_id"] == "opening-difference"][0]
    assert diff["debit"] == Decimal(10000) and diff["classification"] == "Asset"
    assert any("Difference in opening balances" in n for n in result["notes"])
    for month in ("Apr 2026", "Oct 2026"):
        assert cell(store, "BalanceSheet", "Total Assets", month) == \
            cell(store, "BalanceSheet", "Total Liabilities and Equity", month)


# -- reports ------------------------------------------------------------------------------------


def test_profit_and_loss_by_month(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "ProfitAndLoss", "Sales", "Sep 2026") == 20000
    assert cell(store, "ProfitAndLoss", "Purchases", "Oct 2026") == 8000
    assert cell(store, "ProfitAndLoss", "Rent", "Oct 2026") == 600
    assert cell(store, "ProfitAndLoss", "Gross Profit", "Total") == 12000
    assert cell(store, "ProfitAndLoss", "Net Income", "Total") == 11400
    assert cell(store, "ProfitAndLoss", "Net Income", "Oct 2026") == -8600
    path = rows(store, "SELECT DISTINCT row_path FROM report_cells WHERE report_name = 'ProfitAndLoss' "
                       "AND row_label = 'Purchases'")
    assert path == [{"row_path": "Cost of Goods Sold"}]


def test_balance_sheet_by_month_balances(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "BalanceSheet", "Total Assets", "Oct 2026") == 212800
    assert cell(store, "BalanceSheet", "Total Current Assets", "Oct 2026") == 212800
    assert cell(store, "BalanceSheet", "Total Current Liabilities", "Oct 2026") == 13400
    assert cell(store, "BalanceSheet", "Total Partner Funds", "Oct 2026") == 30000
    assert cell(store, "BalanceSheet", "Total Liabilities", "Oct 2026") == 43400
    assert cell(store, "BalanceSheet", "Retained Earnings", "Oct 2026") == 8000
    assert cell(store, "BalanceSheet", "Net Income", "Oct 2026") == 11400
    assert cell(store, "BalanceSheet", "Total Assets", "Apr 2026") == 159800
    for month in ("Apr 2026", "Sep 2026", "Oct 2026"):
        assert cell(store, "BalanceSheet", "Total Assets", month) == \
            cell(store, "BalanceSheet", "Total Liabilities and Equity", month)


def test_stock_is_valued_as_tallyprime_values_its_stock_items(fake, connector, store):
    # 5,000 of opening stock, balanced by capital; down to 3,000 after the sale of 5 Sep, up to 11,000 after the
    # purchase of 2 Oct (Tally writes debit values negative).
    fake.openings["Capital"] = "155000.00"
    fake.stock = [("20250331", "-5000.00"), ("20260905", "-3000.00"), ("20261002", "-11000.00")]
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)

    tb = {r["account_name"]: r for r in rows(store, "SELECT * FROM trial_balance")}
    assert tb["Closing Stock"]["debit"] == 11000 and tb["Closing Stock"]["classification"] == "Asset"
    assert tb["Change in Stock"]["credit"] == 6000  # this financial year: 5,000 on 31 Mar to 11,000
    assert "Difference in opening balances" not in tb  # the opening stock balances the openings
    assert sum(r["debit"] for r in tb.values()) == sum(r["credit"] for r in tb.values())

    assert cell(store, "BalanceSheet", "Closing Stock", "Apr 2026") == 5000
    assert cell(store, "BalanceSheet", "Closing Stock", "Sep 2026") == 3000
    assert cell(store, "BalanceSheet", "Closing Stock", "Oct 2026") == 11000
    assert cell(store, "BalanceSheet", "Total Assets", "Oct 2026") == 212800 + 11000
    for month in ("Apr 2026", "Sep 2026", "Oct 2026"):
        assert cell(store, "BalanceSheet", "Total Assets", month) == \
            cell(store, "BalanceSheet", "Total Liabilities and Equity", month)
    assert cell(store, "ProfitAndLoss", "Change in Stock", "Sep 2026") == 2000
    assert cell(store, "ProfitAndLoss", "Change in Stock", "Oct 2026") == -8000
    assert cell(store, "ProfitAndLoss", "Net Income", "Total") == 11400 + 6000
    path = rows(store, "SELECT DISTINCT row_path FROM report_cells WHERE report_name = 'ProfitAndLoss' "
                       "AND row_label = 'Change in Stock'")
    assert path == [{"row_path": "Cost of Goods Sold"}]
    # Each month's change is in the ledger, so the ledger adds up to the trial balance.
    stock = rows(store, "SELECT transaction_date, account_name, debit, credit, account_type, account_classification "
                        "FROM general_ledger WHERE transaction_type = 'Stock Valuation' ORDER BY transaction_date, "
                        "line_item_id")
    assert [(r["transaction_date"], r["account_name"], r["debit"], r["credit"]) for r in stock] == [
        (date(2026, 9, 30), "Closing Stock", 0, 2000), (date(2026, 9, 30), "Change in Stock", 2000, 0),
        (date(2026, 10, 31), "Closing Stock", 8000, 0), (date(2026, 10, 31), "Change in Stock", 0, 8000)]
    assert (stock[0]["account_type"], stock[1]["account_classification"]) == ("Current Assets", "Expense")
    # A month end is read as the next month's opening, a day Educational mode accepts; each day once.
    assert ("20261001", "20261001") in fake.stock_requests()
    assert len(fake.stock_requests()) == len(set(fake.stock_requests())) == 20  # opening, then 19 month ends
    assert any("Stock is valued as TallyPrime values" in n for n in result["notes"])


def test_the_current_months_stock_is_dated_today(fake, connector, store):
    """The sync loop pulls up to the end of the current month; its stock entry is valued and dated today,
    so the trial balance as of today has it."""
    fake.openings["Capital"] = "155000.00"
    fake.stock = [("20250331", "-5000.00"), ("20260905", "-3000.00"), ("20261002", "-11000.00")]
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    today = date(2026, 10, 20)
    connector.pull_recent(store, ["2026-10"], date(2026, 4, 1), AS_OF, today)
    october = rows(store, "SELECT transaction_date, debit FROM general_ledger WHERE transaction_type = "
                          "'Stock Valuation' AND account_name = 'Closing Stock' AND transaction_date > ?",
                   [date(2026, 9, 30)])
    assert october == [{"transaction_date": today, "debit": 8000}]
    assert ("20261001", "20261020") in fake.stock_requests()  # the closing value of 1 to 20 October
    tb = {r["account_name"]: r for r in rows(store, "SELECT * FROM trial_balance")}
    assert tb["Closing Stock"]["as_of"] == today and tb["Closing Stock"]["debit"] == 11000


def test_stock_in_hand_ledgers_mean_stock_items_are_not_valued(fake, connector, store):
    fake.stock = [("20250331", "-5000.00")]
    fake.extra_ledgers = [("Closing Stock (books)", "Stock-in-Hand", "-5000.00", None)]
    fake.openings["Capital"] = "155000.00"
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    names = {r["account_name"] for r in rows(store, "SELECT account_name FROM trial_balance")}
    assert "Closing Stock (books)" in names and "Closing Stock" not in names and "Change in Stock" not in names
    assert fake.stock_requests() == []
    assert any("Stock-in-Hand has ledgers" in n for n in result["notes"])


def test_aging_from_party_balances(connector, store):
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "AgedReceivables", "Acme Retail", "31 - 60") == 23600  # GS-1, 56 days old
    assert cell(store, "AgedReceivables", "TOTAL", "Total") == 23600
    assert cell(store, "AgedPayables", "Supplier Co", "1 - 30") == 8000
    assert cell(store, "AgedReceivableDetail", "Acme Retail", "Open Balance") == 23600
    num = rows(store, "SELECT value_text FROM report_cells WHERE report_name = 'AgedReceivableDetail' "
                      "AND row_label = 'Acme Retail' AND column_title = 'Num'")
    assert num == [{"value_text": "GS-1"}]
    assert any("bill-wise" in n for n in result["notes"])


def test_open_items_are_first_in_first_out():
    acme = Chart([], [ET.fromstring('<LEDGER NAME="Acme"><PARENT/></LEDGER>')]).get("Acme")
    entries = [{"date": date(2026, 6, 1), "net": Decimal(1000), "type": "Sales", "number": "1", "id": "a"},
               {"date": date(2026, 8, 15), "net": Decimal(500), "type": "Sales", "number": "2", "id": "b"},
               {"date": date(2026, 9, 1), "net": Decimal(-1200), "type": "Receipt", "number": "3", "id": "c"}]
    items = open_items(acme, entries, date(2026, 10, 31), receivable=True)
    assert [(i["_number"], i["_balance"], i["_total"], i["_bucket"]) for i in items] == [("2", 300, 500, 3)]
    entries.append({"date": date(2026, 10, 1), "net": Decimal(-400), "type": "Receipt", "number": "4", "id": "d"})
    credit = open_items(acme, entries, date(2026, 10, 31), receivable=True)
    assert [(i["_type"], i["_balance"], i["_bucket"]) for i in credit] == [("Unapplied balance", -100, 0)]


def test_pull_recent_reads_only_the_requested_months(fake, connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    fake.requests.clear()
    fake.filters.clear()
    result = connector.pull_recent(store, ["2026-10", "2026-09", "2026-10"], date(2026, 4, 1), AS_OF, AS_OF)
    assert [f[2:] for f in fake.filters] == [("20260901", "20261001"), ("20261001", "20261101")]
    assert set(result["general_ledger"]) == {"Accrual.2026-09", "Accrual.2026-10"}
    assert cell(store, "BalanceSheet", "Total Assets", "Oct 2026") == 212800  # older months still stored
    assert cell(store, "AgedReceivables", "Acme Retail", "31 - 60") == 23600
    with pytest.raises(ValueError, match="YYYY-MM"):
        connector.pull_recent(store, ["2026-9"], date(2026, 4, 1), AS_OF, AS_OF)


def test_master_data(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    found = rows(store, "SELECT entity_type, count(*) AS n FROM master_data GROUP BY entity_type ORDER BY 1")
    assert {r["entity_type"]: r["n"] for r in found} == {"Account": len(LEDGERS), "Company": 1, "Contact": 2,
                                                          "Group": len(GROUPS), "Item": 1,
                                                          "VoucherType": len(VOUCHER_TYPES)}
    contact = rows(store, "SELECT * FROM master_data WHERE entity_type = 'Contact' AND name = 'Acme Retail'")[0]
    assert '"contact_type": "Customer"' in contact["record_json"] and "07AABCA1234A1Z5" in contact["record_json"]
    assert contact["parent_id"] == f"{GUID}-g0013"  # Delhi Debtors


def test_changed_months_is_unknown(connector, store):
    assert connector.changed_months(store, datetime(2026, 10, 1, tzinfo=timezone.utc),
                                    datetime.now(timezone.utc)) is None


def test_cash_basis_is_refused(connector, store):
    with pytest.raises(ValueError, match="accrual"):
        connector.pull_general_ledger(store, date(2026, 4, 1), AS_OF, basis="Cash")


def test_a_voucher_entry_keeps_a_single_cost_centre():
    from xml.etree import ElementTree as ET

    from yoraito_core.connectors.tally.vouchers import voucher_entries

    voucher = ET.fromstring("""
    <VOUCHER>
      <ALLLEDGERENTRIES.LIST>
        <LEDGERNAME>Rent</LEDGERNAME><AMOUNT>-100</AMOUNT>
        <COSTCENTREALLOCATIONS.LIST><NAME>Marketing</NAME><AMOUNT>100</AMOUNT></COSTCENTREALLOCATIONS.LIST>
      </ALLLEDGERENTRIES.LIST>
      <ALLLEDGERENTRIES.LIST>
        <LEDGERNAME>Cash</LEDGERNAME><AMOUNT>100</AMOUNT>
        <COSTCENTREALLOCATIONS.LIST><NAME>Marketing</NAME><AMOUNT>60</AMOUNT></COSTCENTREALLOCATIONS.LIST>
        <COSTCENTREALLOCATIONS.LIST><NAME>Sales</NAME><AMOUNT>40</AMOUNT></COSTCENTREALLOCATIONS.LIST>
      </ALLLEDGERENTRIES.LIST>
    </VOUCHER>""")
    rent, cash = voucher_entries(voucher)
    assert rent.cost_centre == "Marketing"
    assert cash.cost_centre is None  # split across two centres, so no single segment
