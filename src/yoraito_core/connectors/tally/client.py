"""TallyPrime client: XML over HTTP to the TallyPrime running on the user's PC.

Facts from Tally's documentation (help.tallysolutions.com, checked 11 Nov 2026):

* TallyPrime answers XML over HTTP once its HTTP server is enabled; the
  default port is 9000 and the endpoint is ``http://<host>:9000``
  (https://help.tallysolutions.com/xml-interface/). TallyPrime must be running
  on that port and at least one company must be loaded (Company > Select)
  (https://help.tallysolutions.com/pre-requisites-for-integrations/). The two
  pages give different menu paths for the setting (F1 Help > Settings >
  Advanced Configuration; Exchange > Data Synchronization, "TallyPrime acts
  as" Server or Both, Port), so the error message names both.
* Requests are HTTP POSTs whose body is the XML message; UTF-8 is the default
  content type, UTF-16 and ASCII are also accepted. Responses carry
  ``HEADER/STATUS`` (1 success, 0 failure; the prerequisites page also lists -1)
  (pre-requisites-for-integrations).
* A message is an ``ENVELOPE`` with a ``HEADER`` (``VERSION``,
  ``TALLYREQUEST`` Export/Import/Execute, ``TYPE`` Data/Collection/Object/
  Function, ``ID``) and a ``BODY/DESC`` holding ``STATICVARIABLES``
  (``SVCURRENTCOMPANY``, ``SVFROMDATE``, ``SVTODATE``, ``SVEXPORTFORMAT`` =
  ``$$SysName:XML``) and optional inline ``TDL``
  (https://help.tallysolutions.com/understanding-tally-xml-tags/).
* A collection defined inline (``COLLECTION NAME=.. ISINITIALIZE="Yes"`` with
  ``TYPE`` and ``NATIVEMETHOD``) is exported with ``TYPE`` Collection; the
  response is ``BODY/DATA/COLLECTION`` holding one element per object, named
  after the object type, e.g. ``<LEDGER NAME=".." RESERVEDNAME="">
  <OPENINGBALANCE TYPE="Amount">5000.00</OPENINGBALANCE>``
  (Case Study I, https://help.tallysolutions.com/article/DeveloperReference/integration-capabilities/case_study_1.htm).
* Exported vouchers use the same tags as the import format (``VOUCHER``,
  ``DATE``, ``VOUCHERTYPENAME``, ``ALLLEDGERENTRIES.LIST``, ...)
  (https://help.tallysolutions.com/sample-xml/).
* Errors come back as ``STATUS`` 0 with the reason in ``LINEERROR`` or as the
  text of ``DATA`` (sample-xml, "Examples of few possible errors").

Seen on TallyPrime 7.2 with a real company (17 Nov 2026), where it differs
from or goes beyond the documentation:

* Encoding: a UTF-8 request gets a UTF-8 response in which every character
  outside ASCII is replaced by ``?`` (the company's currency ``₹`` comes back as
  ``?``, and so would names in Hindi or with accents). A UTF-16 request gets a
  UTF-16 response (no byte-order mark) with the characters intact, so this
  client sends UTF-16.
* Vouchers: the ``DayBook`` report, which the sample-xml page uses for
  "Gathering data", ignores ``SVFROMDATE`` and ``SVTODATE`` in any date format
  and returns the vouchers of TallyPrime's current date. A ``Voucher``
  collection holds the vouchers of the period, and a TDL ``FILTER`` on ``$Date``
  narrows it (in that formula ``>=`` and ``<`` work; ``<=`` and ``NOT`` matched no
  voucher at all, so they are not used).
* Educational mode, which TallyPrime runs in without a licence, accepts only
  the 1st, 2nd and 31st of a month: another day in ``SVFROMDATE`` or
  ``SVTODATE`` is ignored (a period from 3 June returned the current financial
  year; one to 30 April ran to the end of the data), and a date literal for
  another day in a formula matches nothing. So :meth:`TallyClient.vouchers`
  asks for whole months, from the 1st of the month to the 1st of the next, over
  a period that starts on the 1st of the books' first month, and keeps the
  requested dates itself. That is also right with a licence.
* Collection responses carry ``BODY/DESC/CMPINFO`` with counts named after
  object types (``<VOUCHER>0</VOUCHER>``, ``<LEDGER>0</LEDGER>``), so objects are
  read from ``COLLECTION``'s children, never by searching the whole response.
* The company's base currency symbol is its ``CurrencyName`` (``₹``);
  ``BaseCurrencySymbol`` is not returned.
* Dates: ``SVFROMDATE`` and ``SVTODATE`` are sent as ``YYYYMMDD`` with
  ``TYPE="Date"``, which the ledger closing balances follow. Date literals in
  TDL formulae are written ``1-Apr-2025``.

Where the documentation is unclear:

* The answer when ``SVCURRENTCOMPANY`` names a company that is not open is
  not documented. The connector lists the open companies first and stops with
  :class:`TallyCompanyNotOpen` instead of relying on that message; a
  ``LINEERROR`` that names ``SVCurrentCompany`` is mapped to the same error.

Not documented, handled defensively: Tally can emit character references XML
1.0 forbids (``&#4;``) and control characters, which are stripped before
parsing; UTF-16 responses are recognised with or without a byte-order mark;
namespace prefixes such as ``UDF:`` are flattened so an undeclared prefix
cannot break parsing.

Tally serves one request at a time, so this client sends requests one after
another (a lock), and the connector asks for vouchers a month at a time. A
request that asks for too much keeps TallyPrime busy long after the client has
given up (an unfiltered export of every voucher with every field ran for 45
minutes and 4 GB before TallyPrime was closed), so every export names the
fields it needs.
"""

from __future__ import annotations

import codecs
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET  # nosec B405 - Tally responses are parsed only in tally/client.py, which refuses any DOCTYPE or ENTITY declaration first
from collections.abc import Callable, Iterable
from datetime import date, timedelta
from xml.sax.saxutils import escape, quoteattr  # nosec B406 - escape/quoteattr only write XML; nothing is parsed with xml.sax

import httpx

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 9000


class TallyError(Exception):
    """Base class for everything that can go wrong talking to TallyPrime."""


class TallyUnavailable(TallyError):
    """Nothing answered at the configured host and port, or it did not answer in time."""


class TallyCompanyNotOpen(TallyError):
    """TallyPrime is running but the configured company is not open in it."""


class TallyResponseError(TallyError):
    """TallyPrime (or whatever answered) sent something that is not a usable Tally response."""


# -- parsing ----------------------------------------------------------------------------------

_CHAR_REF = re.compile(r"&#([xX][0-9A-Fa-f]+|[0-9]+);")
_FORBIDDEN = (*range(0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0xFFFE, 0xFFFF)  # raw characters XML 1.0 forbids
_CONTROL = re.compile("[%s]" % "".join(re.escape(chr(c)) for c in _FORBIDDEN))
_BARE_AMP = re.compile(r"&(?!(?:#[0-9]+|#[xX][0-9A-Fa-f]+|[A-Za-z_][\w.-]*);)")
_NS_DECL = re.compile(r"""\s+xmlns(?::[\w.-]+)?\s*=\s*(?:"[^"]*"|'[^']*')""")
_PREFIXED_TAG = re.compile(r"<(/?)([A-Za-z_][\w.-]*):([A-Za-z_][\w.-]*)")
_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")
_DTD = re.compile(r"<!(?:DOCTYPE|ENTITY)", re.IGNORECASE)


def _xml_char(code: int) -> bool:
    return code in (0x9, 0xA, 0xD) or 0x20 <= code <= 0xD7FF or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF


def _char_ref(match: re.Match) -> str:
    ref = match.group(1)
    code = int(ref[1:], 16) if ref[0] in "xX" else int(ref)
    return match.group(0) if _xml_char(code) else ""


def sanitize(text: str) -> str:
    """Make Tally's output parseable: drop characters XML 1.0 forbids (raw or as
    ``&#4;``-style references), escape stray ``&``, flatten namespace prefixes."""
    text = _CHAR_REF.sub(_char_ref, text)
    text = _CONTROL.sub("", text)
    text = _BARE_AMP.sub("&amp;", text)
    text = _NS_DECL.sub("", text)
    return _PREFIXED_TAG.sub(lambda m: f"<{m.group(1)}{m.group(2)}.{m.group(3)}", text)


def decode(content: bytes) -> str:
    if content.startswith(codecs.BOM_UTF8):
        return content[3:].decode("utf-8", "replace")
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return content.decode("utf-16", "replace")
    if len(content) >= 2 and content[0] != 0 and content[1] == 0:
        return content.decode("utf-16-le", "replace")
    if len(content) >= 2 and content[0] == 0 and content[1] != 0:
        return content.decode("utf-16-be", "replace")
    return content.decode("utf-8", "replace")


def parse(content: bytes) -> ET.Element:
    """Parse a Tally response into an element tree, or raise :class:`TallyResponseError`."""
    text = _DECLARATION.sub("", sanitize(decode(content))).strip()
    if not text:
        raise TallyResponseError("TallyPrime sent an empty response")
    if _DTD.search(text):
        raise TallyResponseError("refusing a response with a DOCTYPE or ENTITY declaration")
    try:
        return ET.fromstring(text)  # nosec B314 - the text was checked above: a DOCTYPE or ENTITY declaration is refused, so no entity expansion
    except ET.ParseError as exc:
        raise TallyResponseError(f"the response is not valid XML ({exc}); first bytes: {text[:120]!r}") from exc


def check(root: ET.Element, company: str | None = None) -> ET.Element:
    """Raise if ``root`` is not a successful Tally export response."""
    if root.tag.upper() != "ENVELOPE":
        raise TallyResponseError(f"expected a Tally ENVELOPE, got <{root.tag}>; is this TallyPrime's port?")
    status = (root.findtext("HEADER/STATUS") or "").strip()
    errors = [e.text.strip() for e in root.iter("LINEERROR") if e.text and e.text.strip()]
    if not errors and status in ("", "1"):
        return root
    message = "; ".join(errors)
    if not message:
        data = root.find("BODY/DATA")
        message = " ".join((data.itertext() if data is not None else [])).strip() or f"STATUS {status}"
    if "svcurrentcompany" in message.lower():
        raise TallyCompanyNotOpen(f"TallyPrime could not select the company {company!r}: {message}. "
                                  "Open it in TallyPrime (Company > Select).")
    raise TallyResponseError(f"TallyPrime refused the request: {message[:300]}")


# -- requests ---------------------------------------------------------------------------------


def tally_date(day: date) -> str:
    return f"{day:%Y%m%d}"


def _static_variables(company: str | None, from_date: date | None, to_date: date | None,
                      extra: dict[str, str] | None = None) -> str:
    parts = ["<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"]
    if company:
        parts.append(f"<SVCURRENTCOMPANY>{escape(company)}</SVCURRENTCOMPANY>")
    if from_date:
        parts.append(f'<SVFROMDATE TYPE="Date">{tally_date(from_date)}</SVFROMDATE>')
    if to_date:
        parts.append(f'<SVTODATE TYPE="Date">{tally_date(to_date)}</SVTODATE>')
    for name, value in (extra or {}).items():
        parts.append(f"<{name}>{escape(value)}</{name}>")
    return "<STATICVARIABLES>" + "".join(parts) + "</STATICVARIABLES>"


def tdl_string(value: str) -> str:
    """A TDL string constant. TallyPrime evaluates ``CHILDOF`` as a formula: an empty value opens a "Bad formula"
    box on the user's screen and blocks every later request until someone closes it, and a name with brackets can
    read as a function call. A quoted constant is read as text; a name holding a double quote cannot be quoted, so
    it is refused before anything is sent."""
    if not value or not value.strip():
        raise ValueError("an empty name cannot be sent to TallyPrime")
    if '"' in value:
        raise ValueError(f"the name {value!r} holds a double quote, which a TallyPrime formula cannot carry")
    return f'"{value}"'


def collection_request(name: str, object_type: str, methods: Iterable[str], company: str | None = None,
                       from_date: date | None = None, to_date: date | None = None, child_of: str | None = None) -> str:
    """Export of a collection defined inline, as in Tally's Case Study I. ``child_of`` limits it to the children of
    one object (the batches of one stock item, for example)."""
    native = "".join(f"<NATIVEMETHOD>{escape(m)}</NATIVEMETHOD>" for m in methods)
    child = f"<CHILDOF>{escape(tdl_string(child_of))}</CHILDOF>" if child_of is not None else ""
    return (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE>"
        f"<ID>{escape(name)}</ID></HEADER><BODY><DESC>{_static_variables(company, from_date, to_date)}"
        f"<TDL><TDLMESSAGE><COLLECTION NAME={quoteattr(name)} ISINITIALIZE=\"Yes\"><TYPE>{escape(object_type)}</TYPE>"
        f"{child}{native}</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# What the connector reads from a voucher (see vouchers.py). Named, never "*": TallyPrime builds the
# whole answer before sending it, and every field of every voucher is far more than it can manage.
VOUCHER_FIELDS = (
    "Date", "VoucherTypeName", "VoucherNumber", "Narration", "GUID", "MasterID", "PartyLedgerName",
    "IsCancelled", "IsOptional", "IsDeleted", "IsInvoice",
    "AllLedgerEntries.LedgerName", "AllLedgerEntries.Amount", "AllLedgerEntries.IsDeemedPositive",
    "AllInventoryEntries.AccountingAllocations.LedgerName", "AllInventoryEntries.AccountingAllocations.Amount",
    "AllInventoryEntries.AccountingAllocations.IsDeemedPositive",
)

# The stock items of a voucher, with their batches and godowns (TallyPrime 7.2, 4 Dec 2026: a purchase, a journal that
# adds cost to stock and a stock journal all answer with these). Asked for only by readers that use them, so the
# general ledger sync does not fetch them.
INVENTORY_FIELDS = (
    "AllInventoryEntries.StockItemName", "AllInventoryEntries.ActualQty", "AllInventoryEntries.Rate",
    "AllInventoryEntries.Amount", "AllInventoryEntries.IsDeemedPositive",
    "AllInventoryEntries.BatchAllocations.BatchName", "AllInventoryEntries.BatchAllocations.GodownName",
    "AllInventoryEntries.BatchAllocations.ActualQty", "AllInventoryEntries.BatchAllocations.Amount",
    "AllLedgerEntries.InventoryAllocations.StockItemName", "AllLedgerEntries.InventoryAllocations.ActualQty",
    "AllLedgerEntries.InventoryAllocations.Rate", "AllLedgerEntries.InventoryAllocations.Amount",
    "AllLedgerEntries.InventoryAllocations.BatchAllocations.BatchName",
    "AllLedgerEntries.InventoryAllocations.BatchAllocations.GodownName",
    "AllLedgerEntries.InventoryAllocations.BatchAllocations.ActualQty",
    "AllLedgerEntries.InventoryAllocations.BatchAllocations.Amount",
)


def tdl_date(day: date) -> str:
    """A date literal for a TDL formula: ``$$Date:"1-Apr-2025"``."""
    return f'$$Date:"{day.day}-{_MONTHS[day.month - 1]}-{day.year}"'


def _first_of_month(day: date) -> date:
    return day.replace(day=1)


def _first_of_next_month(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def voucher_request(company: str, period_start: date, start: date, end: date,
                    fields: Iterable[str] = VOUCHER_FIELDS) -> str:
    """The vouchers of the whole months ``start``..``end`` fall in: a ``Voucher``
    collection over the period from the 1st of ``period_start``'s month (the
    books' beginning), narrowed by a TDL filter whose dates are all 1sts of a
    month. See the module docstring for why."""
    lower, upper = _first_of_month(start), _first_of_next_month(end)
    formula = f"$Date >= {tdl_date(lower)} AND $Date < {tdl_date(upper)}"
    period = _first_of_month(min(period_start, start))
    name = "Yoraito Vouchers"
    return (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE>"
        f"<ID>{name}</ID></HEADER><BODY><DESC>{_static_variables(company, period, upper - timedelta(days=1))}"
        f"<TDL><TDLMESSAGE><COLLECTION NAME=\"{name}\" ISINITIALIZE=\"Yes\"><TYPE>Voucher</TYPE>"
        f"<FETCH>{escape(','.join(fields))}</FETCH><FILTER>YoraitoInPeriod</FILTER></COLLECTION>"
        f"<SYSTEM TYPE=\"Formulae\" NAME=\"YoraitoInPeriod\">{escape(formula)}</SYSTEM>"
        "</TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )


def same_company(name: str) -> str:
    """A company name with what people cannot see or type taken out: case, repeated and special spaces, and the
    different dashes. Only for finding the open company a typed name means; TallyPrime is always sent its own name."""
    text = unicodedata.normalize("NFKC", name)
    text = "".join("-" if unicodedata.category(c) == "Pd" else c for c in text if unicodedata.category(c) != "Cf")
    return " ".join(text.split()).casefold()


def collection_objects(root: ET.Element, object_type: str) -> list[ET.Element]:
    """The objects of an exported collection: the children of ``COLLECTION``, or,
    if Tally wrapped them differently, the elements named after the type that are
    objects (with attributes or children), not the counts in ``DESC/CMPINFO``."""
    collection = root.find(".//COLLECTION")
    if collection is not None:
        return [e for e in collection if e.tag.upper() == object_type.upper()]
    return [e for e in root.iter(object_type.upper()) if e.attrib or len(e)]


class TallyClient:
    """Talks to one company in one TallyPrime. Connection settings are the host,
    the port and the company's name as TallyPrime shows it; there are no secrets."""

    def __init__(self, company: str, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 http: httpx.Client | None = None, timeout: float = 300.0, pause: float = 0.0,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not company or not company.strip():
            raise ValueError("the Tally company name is required")
        if not re.fullmatch(r"[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]", host or ""):
            raise ValueError(f"not a host name or IP address: {host!r}")
        if not 1 <= int(port) <= 65535:
            raise ValueError(f"not a TCP port: {port!r}")
        self.company = company.strip()
        self.host = host
        self.port = int(port)
        # trust_env=False: a proxy set in the environment must not carry requests meant for the local Tally.
        self.http = http or httpx.Client(trust_env=False)
        self.timeout = timeout
        self.pause = pause  # seconds between requests, to leave TallyPrime room for its user
        self.sleep = sleep
        self._lock = threading.Lock()
        self._last: float | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def post(self, body: str, company: str | None = None) -> ET.Element:
        """Send one XML request and return the checked response."""
        return check(parse(self._send(body)), company)

    def import_data(self, body: str) -> ET.Element:
        """Send an Import Data request and return TallyPrime's answer unchecked: a refused import still carries the
        counters and LINEERROR text the caller needs (see :mod:`.imports`)."""
        root = parse(self._send(body))
        if root.tag.upper() == "RESPONSE" and (root.text or "").strip():
            # TallyPrime's answer to a request it does not take, e.g. "Unknown Request, cannot be processed".
            raise TallyResponseError(f"TallyPrime did not take the import request: {root.text.strip()}")
        if root.tag.upper() != "ENVELOPE":
            raise TallyResponseError(f"expected a Tally ENVELOPE, got <{root.tag}>; is this TallyPrime's port?")
        return root

    def create_journal_entry(self, entry, optional: bool = True, dry_run: bool = False) -> dict:
        """Post a journal voucher. Optional by default, so a person in TallyPrime makes it regular."""
        from ..writes import JournalEntry, WriteResult  # noqa: F401
        from .imports import Voucher, VoucherLine, import_request, parse_reply
        if not hasattr(entry, "lines"):
            raise ValueError("create_journal_entry expects a connectors.writes.JournalEntry")
        lines = [VoucherLine(line.account, (line.debit or line.credit), bool(line.debit), line.description)
                 for line in entry.lines]
        voucher = Voucher(entry.day, "Journal", entry.memo or entry.reference, lines,
                          reference=entry.reference, optional=optional)
        request = import_request(self.company, voucher)
        if dry_run:
            return WriteResult("tally", "journal_entry", True, raw={"xml": request}, dry_run=True)
        reply = parse_reply(self.import_data(request))
        return WriteResult("tally", "journal_entry", reply.refusal is None, reply.voucher_id,
                           raw={"error": reply.refusal, "created": reply.created, "altered": reply.altered})

    def create_expense(self, expense, optional: bool = True, dry_run: bool = False) -> dict:
        """Post an expense as a Payment voucher: expense lines debit, the paid-from account credits."""
        from ..writes import WriteResult
        from .imports import Voucher, VoucherLine, import_request, parse_reply
        if not expense.lines:
            raise ValueError("an expense needs at least one line")
        if not expense.payment_account:
            raise ValueError("Tally needs the ledger the expense was paid from")
        debit = sum((line.amount for line in expense.lines), 0)
        lines = [VoucherLine(line.account, line.amount, True, line.description) for line in expense.lines]
        lines.append(VoucherLine(expense.payment_account, debit, False, expense.memo))
        voucher = Voucher(expense.day, "Payment", expense.memo or expense.reference, lines,
                          reference=expense.reference, party_ledger=expense.vendor, optional=optional)
        request = import_request(self.company, voucher)
        if dry_run:
            return WriteResult("tally", "expense", True, raw={"xml": request}, dry_run=True)
        reply = parse_reply(self.import_data(request))
        return WriteResult("tally", "expense", reply.refusal is None, reply.voucher_id,
                           raw={"error": reply.refusal})

    def _send(self, body: str) -> bytes:
        with self._lock:
            if self.pause and self._last is not None:
                wait = self.pause - (time.monotonic() - self._last)
                if wait > 0:
                    self.sleep(wait)
            try:
                # UTF-16: TallyPrime answers a UTF-8 request with "?" for every character outside ASCII.
                response = self.http.post(self.base_url, content=body.encode("utf-16-le"), timeout=self.timeout,
                                          headers={"Content-Type": "text/xml;charset=utf-16"})
            except httpx.TimeoutException as exc:
                raise TallyUnavailable(
                    f"TallyPrime at {self.base_url} did not answer within {self.timeout:g} seconds. It answers one "
                    "request at a time and can be busy with a large report; try again, or a shorter period."
                ) from exc
            except httpx.TransportError as exc:
                raise TallyUnavailable(
                    f"Nothing answered at {self.base_url}. Check that TallyPrime is running, that it acts as a "
                    "server ('TallyPrime acts as' Server or Both, under F1 Help > Settings > Connectivity or "
                    "Advanced Configuration, or Exchange > Data Synchronization) and that the port set there is "
                    f"{self.port}."
                ) from exc
            finally:
                self._last = time.monotonic()
        if response.status_code != 200:
            raise TallyResponseError(f"{self.base_url} answered HTTP {response.status_code}; TallyPrime answers "
                                     "200. Is the port the one set in TallyPrime's Connectivity settings?")
        return response.content

    # -- exports ----------------------------------------------------------------------------

    def companies(self) -> list[ET.Element]:
        """The companies open (loaded) in TallyPrime."""
        root = self.post(collection_request("Yoraito Companies", "Company",
                                            ("Name", "GUID", "BooksFrom", "StartingFrom", "CurrencyName")))
        return collection_objects(root, "Company")

    def select_open_company(self) -> str:
        """Make sure the configured company is open in TallyPrime, and use its name exactly as TallyPrime has it.

        A name that differs only in case, spaces or the kind of dash finds its company. Anything else raises
        :class:`TallyCompanyNotOpen` with the names that are open, before a request names a company TallyPrime does
        not have."""
        names = [(elem.get("NAME") or elem.findtext("NAME") or "").strip() for elem in self.companies()]
        names = [name for name in names if name]
        if self.company in names:
            return self.company
        found = [name for name in names if same_company(name) == same_company(self.company)]
        if len(found) == 1:
            self.company = found[0]
            return self.company
        if not names:
            raise TallyCompanyNotOpen("TallyPrime is running but no company is open in it. Open the company in "
                                      "TallyPrime (Company > Select) and try again.")
        listed = "; ".join(f'"{name}"' for name in names)
        raise TallyCompanyNotOpen(f'The company "{self.company}" is not open in TallyPrime. Open now: {listed}. Open '
                                  "the company in TallyPrime, or copy the name exactly as it is shown here into the "
                                  "Tally connection.")

    def collection(self, object_type: str, methods: Iterable[str], from_date: date | None = None,
                   to_date: date | None = None, child_of: str | None = None) -> list[ET.Element]:
        """Every object of ``object_type`` (Group, Ledger, VoucherType, ...) in the company, or the children of
        ``child_of`` only."""
        body = collection_request(f"Yoraito {object_type}", object_type, methods, self.company, from_date, to_date,
                                  child_of)
        return collection_objects(self.post(body, self.company), object_type)

    def vouchers(self, start: date, end: date, period_start: date | None = None,
                 fields: Iterable[str] = VOUCHER_FIELDS) -> list[ET.Element]:
        """The vouchers dated ``start``..``end``, and vouchers without a readable date
        (for the caller to count). ``period_start``: the books' beginning (see
        :func:`voucher_request`); without it, ``start``. ``fields``: what to fetch
        (add :data:`INVENTORY_FIELDS` for stock items and batches)."""
        body = voucher_request(self.company, period_start or start, start, end, fields)
        found = collection_objects(self.post(body, self.company), "Voucher")
        return [v for v in found if not _dated_outside(v, start, end)]


def _dated_outside(voucher: ET.Element, start: date, end: date) -> bool:
    raw = (voucher.findtext("DATE") or "").strip()
    return bool(re.fullmatch(r"\d{8}", raw)) and not tally_date(start) <= raw <= tally_date(end)
