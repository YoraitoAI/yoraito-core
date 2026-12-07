"""NetSuite connector against a fake NetSuite: the OAuth 2.0 token endpoint and
SuiteQL over REST, answering in the shapes Oracle's NetSuite Help Center
documents (checked 11 Nov 2026): paged ``{links, count, hasMore, offset,
totalResults, items}`` bodies, items with their own ``links``, null fields
left out, ``o:errorDetails`` error bodies."""

import base64
import json
import re
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from yoraito_core.connectors.base import Connector, FullSyncRequired
from yoraito_core.connectors.netsuite.auth import (
    NetSuiteAuth, NetSuiteAuthError, authorize_url, domain_label, normalize_account_id,
)
from yoraito_core.connectors.netsuite.client import NetSuiteClient, NetSuiteError, SuiteQLTooManyResults
from yoraito_core.connectors.netsuite.connector import NetSuiteConnector, connections
from yoraito_core.connectors.netsuite.reports import classification
from yoraito_core.ratelimit import RateLimiter
from yoraito_core.secretstore import MemorySecretStore
from yoraito_core.storage import SnapshotStore

ACCOUNT = "1234567_SB1"
HOST = "1234567-sb1.suitetalk.api.netsuite.com"
REDIRECT = "https://auth.example.com/netsuite/callback"
AS_OF = date(2026, 10, 31)
TENANT = f"netsuite-{ACCOUNT}-1"


def jwt(claims: dict) -> str:
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"eyJhbGciOiJQUzI1NiJ9.{part}.sig"


ACCOUNTS = [  # as "SELECT * FROM account" returns them
    {"id": "1", "acctnumber": "1000", "accountsearchdisplaynamecopy": "Checking", "accttype": "Bank"},
    {"id": "2", "acctnumber": "1100", "accountsearchdisplaynamecopy": "Accounts Receivable", "accttype": "AcctRec"},
    {"id": "3", "acctnumber": "2000", "accountsearchdisplaynamecopy": "Accounts Payable", "accttype": "AcctPay"},
    {"id": "4", "acctnumber": "3000", "accountsearchdisplaynamecopy": "Common Stock", "accttype": "Equity"},
    {"id": "5", "acctnumber": "4000", "accountsearchdisplaynamecopy": "Sales", "accttype": "Income"},
    {"id": "6", "acctnumber": "5000", "accountsearchdisplaynamecopy": "Cost of Goods Sold", "accttype": "COGS"},
    {"id": "7", "acctnumber": "6000", "accountsearchdisplaynamecopy": "Rent", "accttype": "Expense"},
    {"id": "8", "acctnumber": "9000", "accountsearchdisplaynamecopy": "Units Sold", "accttype": "Stat"},
    {"id": "9", "acctnumber": "1500", "accountsearchdisplaynamecopy": "Equipment", "accttype": "FixedAsset",
     "isinactive": "T"},
]
for _a in ACCOUNTS:
    _a.setdefault("isinactive", "F")
    _a["fullname"] = _a["accountsearchdisplaynamecopy"]
TYPES = {a["id"]: a["accttype"] for a in ACCOUNTS}

SUBSIDIARIES = [
    {"id": "1", "name": "Parent Co", "fullname": "Parent Co", "currency": "1", "iselimination": "F",
     "isinactive": "F", "fiscalcalendar": "1"},
    {"id": "2", "name": "UK Ltd", "fullname": "Parent Co : UK Ltd", "currency": "2", "parent": "1",
     "iselimination": "F", "isinactive": "F", "fiscalcalendar": "1"},
    {"id": "3", "name": "Parent Co (Elim)", "currency": "1", "parent": "1", "iselimination": "T", "isinactive": "F"},
]
CURRENCIES = [
    {"id": "1", "symbol": "USD", "name": "US Dollar", "isbasecurrency": "T", "isinactive": "F"},
    {"id": "2", "symbol": "GBP", "name": "British Pound", "isbasecurrency": "T", "isinactive": "F"},
    {"id": "3", "symbol": "EUR", "name": "Euro", "isbasecurrency": "F", "isinactive": "F"},
]


def periods():
    out = [{"id": "2025", "periodname": "FY 2025", "startdate": "2025-04-01", "enddate": "2026-03-31",
            "isyear": "T", "isquarter": "F", "isadjust": "F", "fiscalcalendar": "1"},
           {"id": "2026", "periodname": "FY 2026", "startdate": "2026-04-01", "enddate": "2027-03-31",
            "isyear": "T", "isquarter": "F", "isadjust": "F", "fiscalcalendar": "1"}]
    for year, month in [(2025, m) for m in range(4, 13)] + [(2026, m) for m in range(1, 13)]:
        end = (date(year + month // 12, month % 12 + 1, 1).toordinal() - 1)
        out.append({"id": f"{year}{month:02d}", "periodname": f"{date(year, month, 1):%b %Y}",
                    "startdate": f"{year}-{month:02d}-01", "enddate": date.fromordinal(end).isoformat(),
                    "isyear": "F", "isquarter": "F", "isadjust": "F", "parent": str(year if month >= 4 else year - 1)})
    return out


BUDGETS = [  # "FROM budgets b, budgetsmachine bm, accountingperiod p"
    {"header_id": "501", "year_id": "2026", "year_name": "FY 2026", "category_id": "1",
     "category_name": "Budget", "account_id": "5", "account_name": "Sales", "subsidiary_id": "1",
     "class_id": None, "department_id": None, "location_id": None, "customer_id": None, "book_id": "1",
     "period_id": "202604", "period_start": "2026-04-01", "amount": 10000.0},
    {"header_id": "501", "year_id": "2026", "year_name": "FY 2026", "category_id": "1",
     "category_name": "Budget", "account_id": "5", "account_name": "Sales", "subsidiary_id": "1",
     "class_id": None, "department_id": None, "location_id": None, "customer_id": None, "book_id": "1",
     "period_id": "202605", "period_start": "2026-05-01", "amount": 12000.0},
    {"header_id": "502", "year_id": "2026", "year_name": "FY 2026", "category_id": "1",
     "category_name": "Budget", "account_id": "7", "account_name": "Rent", "subsidiary_id": "1",
     "class_id": None, "department_id": None, "location_id": None, "customer_id": None, "book_id": "1",
     "period_id": "202604", "period_start": "2026-04-01", "amount": 300.0},
    {"header_id": "503", "year_id": "2026", "year_name": "FY 2026", "category_id": "1",
     "category_name": "Budget", "account_id": "5", "account_name": "Sales", "subsidiary_id": "1",
     "class_id": None, "department_id": None, "location_id": None, "customer_id": None, "book_id": "1",
     "period_id": "202606", "period_start": "2026-06-01", "amount": 15000.0},
    {"header_id": "504", "year_id": "2026", "year_name": "FY 2026", "category_id": "1",
     "category_name": "Budget", "account_id": "5", "account_name": "Sales", "subsidiary_id": "2",
     "class_id": None, "department_id": None, "location_id": None, "customer_id": None, "book_id": "1",
     "period_id": "202604", "period_start": "2026-04-01", "amount": 999.0},
    {"header_id": "505", "year_id": "2026", "year_name": "FY 2026", "category_id": "1",
     "category_name": "Budget", "account_id": "5", "account_name": "Sales", "subsidiary_id": "1",
     "class_id": None, "department_id": None, "location_id": None, "customer_id": None, "book_id": "2",
     "period_id": "202604", "period_start": "2026-04-01", "amount": 555.0},
]


def line(lid, account, debit=0, credit=0, sub="1", mainline=False, **extra):
    return {"lid": lid, "account": account, "debit": debit, "credit": credit, "sub": sub,
            "mainline": mainline, **extra}


def transactions():
    """(id, type, number, date, period, lines, extra)."""
    def tran(tid, kind, number, day, lines, period=None, **extra):
        return {"id": tid, "type": kind, "tranid": number, "trandate": day, "period": period or day[:7].replace("-", ""),
                "lines": lines, "posting": "T", "voided": "F", "currency": "1", "exchangerate": 1.0,
                "lastmodified": "2026-10-01 12:00:00", **extra}
    return [
        tran(101, "Journal", "JE-1", "2025-06-10", [line(0, "1", 3000), line(1, "4", credit=3000)]),
        tran(102, "CustInvc", "INV-1", "2025-07-15", [line(0, "2", 1000, mainline=True), line(1, "5", credit=1000)],
             entity="201", duedate="2025-08-14", unpaid=0),
        tran(103, "CustPymt", "PAY-1", "2025-08-01", [line(0, "1", 1000, mainline=True), line(1, "2", credit=1000)],
             entity="201"),
        tran(104, "CustInvc", "INV-2", "2026-09-05", [line(0, "2", 5000, mainline=True),
                                                      line(1, "5", credit=5000, cls="11")],
             entity="201", duedate="2026-10-05", unpaid=5000, currency="3", exchangerate=1.1),
        tran(105, "VendBill", "BILL-1", "2026-10-02", [line(0, "3", credit=2000, mainline=True), line(1, "6", 2000)],
             entity="301", duedate="2026-10-17", unpaid=2000),
        # Dated in October, posted to the November period.
        tran(106, "Check", "CHK-1", "2026-10-20", [line(0, "1", credit=500, mainline=True),
                                                   line(1, "7", 500, cls="11", loc="21", memo="October rent")],
             period="202611", entity="301"),
        tran(107, "StatJE", "ST-1", "2026-10-20", [line(0, "8", 7)]),
        tran(108, "CustInvc", "INV-3", "2026-11-03", [line(0, "2", 700, mainline=True), line(1, "5", credit=700)],
             entity="201", duedate="2026-12-03", unpaid=700),
        tran(109, "SalesOrd", "SO-1", "2026-10-10", [line(0, "5", credit=900)], posting="F"),
        tran(201, "Journal", "JE-UK", "2026-10-15", [line(0, "1", 800, sub="2"), line(1, "4", credit=800, sub="2")],
             currency="2"),
    ]


TYPE_NAMES = {"Journal": "Journal", "CustInvc": "Invoice", "CustPymt": "Payment", "VendBill": "Bill",
              "Check": "Check", "StatJE": "Statistical Journal", "SalesOrd": "Sales Order"}
RECORD_TYPES = {"Journal": "journalentry", "CustInvc": "invoice", "CustPymt": "customerpayment",
                "VendBill": "vendorbill", "Check": "check", "StatJE": "statisticaljournalentry",
                "SalesOrd": "salesorder"}
NAMES = {"201": "Acme", "301": "Supplier Co", "11": "East", "21": "HQ", "1": "US Dollar", "3": "Euro"}


class FakeNetSuite:
    def __init__(self, oneworld=True, books_readable=True):
        self.oneworld = oneworld
        self.books_readable = books_readable
        self.transactions = transactions()
        if not oneworld:
            self.transactions = [t for t in self.transactions if all(ln["sub"] == "1" for ln in t["lines"])]
        self.queries: list[tuple[str, int, int]] = []
        self.token_posts: list[tuple[str, str, dict, dict]] = []
        self.fail_next: list[httpx.Response] = []
        self.issued = 0
        self.rotate = True

    # -- OAuth ----------------------------------------------------------------------------

    def token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_posts.append((request.url.host, request.url.path, form, dict(request.headers)))
        if request.url.path.endswith("/revoke"):
            return httpx.Response(200)
        if form.get("refresh_token") == "spent":
            return httpx.Response(400, json={"error": "invalid_grant"})
        self.issued += 1
        body = {"access_token": jwt({"sub": "3;7", "exp": int(time.time()) + 3600, "n": self.issued}),
                "expires_in": 3600, "token_type": "bearer"}
        if form["grant_type"] == "authorization_code" or self.rotate:
            body["refresh_token"] = jwt({"exp": int(time.time()) + 48 * 3600, "n": self.issued})
        return httpx.Response(200, json=body)

    # -- SuiteQL ----------------------------------------------------------------------------

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == HOST, request.url.host
        if "/auth/oauth2/" in request.url.path:
            return self.token(request)
        assert request.url.path == "/services/rest/query/v1/suiteql"
        assert request.headers["Prefer"] == "transient"
        assert request.headers["Authorization"].startswith("Bearer ")
        limit, offset = int(request.url.params["limit"]), int(request.url.params["offset"])
        assert offset % limit == 0, "offset must be divisible by limit"
        sql = json.loads(request.content)["q"]
        self.queries.append((sql, limit, offset))
        if self.fail_next:
            return self.fail_next.pop(0)
        try:
            rows = self.answer(sql)
        except LookupError as exc:
            return httpx.Response(400, json={
                "type": "https://www.w3.org/Protocols/rfc2616/rfc2616-sec10.html#sec10.4.1", "title": "Bad Request",
                "status": 400, "o:errorDetails": [{"detail": str(exc), "o:errorCode": "INVALID_PARAMETER"}]})
        page = rows[offset:offset + limit]
        base = f"https://{HOST}/services/rest/query/v1/suiteql"
        return httpx.Response(200, json={
            "links": [{"rel": "self", "href": f"{base}?limit={limit}&offset={offset}"}],
            "count": len(page), "hasMore": offset + limit < len(rows), "offset": offset, "totalResults": len(rows),
            "items": [{"links": [], **{k: v for k, v in r.items() if v is not None}} for r in page]})

    def answer(self, sql: str) -> list[dict]:
        if "FROM subsidiary" in sql:
            if not self.oneworld:
                raise LookupError("Invalid search query. Search type 'subsidiary' is not available.")
            return SUBSIDIARIES
        if "FROM currency" in sql:
            return CURRENCIES if self.oneworld else [c for c in CURRENCIES if c["symbol"] != "GBP"]
        if "FROM account ORDER BY id" in sql:
            return ACCOUNTS
        if "FROM budgets b, budgetsmachine bm, accountingperiod p" in sql:
            return self.budgets(sql)
        if "FROM accountingperiod" in sql:
            return [{k.upper(): v for k, v in p.items()} for p in periods()]  # result casing can change
        if "FROM accountingbook" in sql:
            if not self.books_readable:
                raise LookupError("Record 'accountingbook' was not found.")
            return [{"id": "1", "isprimary": "T"}, {"id": "2", "isprimary": "F"}]
        if "FROM classification" in sql:
            return [{"id": "11"}]
        if "FROM location" in sql:
            return [{"id": "21"}]
        if "FROM customer" in sql:
            return [{"id": "201", "entityid": "CUST-1", "companyname": "Acme", "isinactive": "F"}]
        if "FROM vendor" in sql:
            return [{"id": "301", "entityid": "VEND-1", "companyname": "Supplier Co", "isinactive": "F"}]
        if "FROM item" in sql:
            return [{"id": "401", "itemid": "W-1", "displayname": "Widget", "isinactive": "F"}]
        if "lastmodifieddate >=" in sql:
            return self.changed(sql)
        if "AS type_name" in sql:
            return self.documents(sql)
        if "amountunpaid <> 0" in sql:
            return self.aging(sql)
        if "AS ym" in sql:
            return self.totals(sql)
        if "AS line_id" in sql:
            return self.ledger(sql)
        raise LookupError(f"unexpected query: {sql[:80]}")

    def budgets(self, sql):
        sub = re.search(r"b\.subsidiary = (\d+)", sql)
        book = re.search(r"b\.accountingbook = (\d+)", sql)
        rows = [r for r in BUDGETS
                if (not sub or r["subsidiary_id"] in (None, sub.group(1)))
                and (not book or r["book_id"] in (None, book.group(1)))]
        return sorted(rows, key=lambda r: (int(r["header_id"]), r["period_start"]))

    def _scope(self, sql):
        sub = re.search(r"tl\.subsidiary = (\d+)", sql)
        book = re.search(r"tal\.accountingbook = (\d+)", sql)
        return (sub.group(1) if sub else None), (book.group(1) if book else None)

    def lines(self, sql):
        """TAL rows the ledger filters keep: posting, money accounts, the tenant's book and subsidiary."""
        assert "tal.posting = 'T'" in sql and "NOT IN ('STAT', 'NONPOSTING')" in sql
        sub, book = self._scope(sql)
        for t in self.transactions:
            for ln in t["lines"]:
                for tal_book in ("1", "2"):  # Multi-Book: one accounting line per book
                    if (book and tal_book != book) or (sub and ln["sub"] != sub) or t["posting"] != "T" \
                            or TYPES[ln["account"]].upper() in ("STAT", "NONPOSTING"):
                        continue
                    yield t, ln

    def totals(self, sql):
        dates = re.findall(r"TO_DATE\('(\d{4}-\d{2}-\d{2})'", sql)
        start, end = (dates[0], dates[1]) if len(dates) == 2 else ("0000", dates[0])
        groups = {}
        for t, ln in self.lines(sql):
            if start <= t["trandate"] <= end:
                n, gross = groups.get(t["trandate"][:7], (0, 0))
                groups[t["trandate"][:7]] = (n + 1, gross + abs(ln["debit"] - ln["credit"]))
        return [{"ym": m, "lines": str(n), "gross": float(g)} for m, (n, g) in sorted(groups.items())]

    def ledger(self, sql):
        first, last = re.findall(r"TO_DATE\('(\d{4}-\d{2}-\d{2})'", sql)
        rows = []
        for t, ln in self.lines(sql):
            if not first <= t["trandate"] <= last:
                continue
            entity = t.get("entity")
            rows.append({
                "tran_id": str(t["id"]), "tranid": t["tranid"], "tran_type": t["type"],
                "tran_type_name": TYPE_NAMES[t["type"]], "record_type": RECORD_TYPES[t["type"]],
                "trandate": t["trandate"], "period": t["period"], "currency": t["currency"],
                "exchangerate": t["exchangerate"], "tran_entity": entity, "tran_entity_name": NAMES.get(entity),
                "line_id": str(ln["lid"]), "line_memo": ln.get("memo"), "class_id": ln.get("cls"),
                "class_name": NAMES.get(ln.get("cls")), "location_id": ln.get("loc"),
                "location_name": NAMES.get(ln.get("loc")), "account": ln["account"],
                "debit": float(ln["debit"]) if ln["debit"] else None,
                "credit": float(ln["credit"]) if ln["credit"] else None,
            })
        return sorted(rows, key=lambda r: (int(r["tran_id"]), int(r["line_id"])))

    def changed(self, sql):
        after = re.search(r"TO_DATE\('([\d\- :]+)', 'YYYY-MM-DD HH24:MI:SS'\)", sql).group(1)
        sub, _ = self._scope(sql)
        return [{"tran_id": str(t["id"]), "trandate": t["trandate"], "posting": t["posting"]}
                for t in self.transactions if t["lastmodified"] >= after
                and (sub is None or any(ln["sub"] == sub for ln in t["lines"]))]

    def documents(self, sql):
        sub = re.search(r"tl\.subsidiary = (\d+)", sql)
        rows = []
        for t in self.transactions:
            if sub and not any(ln["sub"] == sub.group(1) for ln in t["lines"]):
                continue
            total = sum(float(ln["debit"]) for ln in t["lines"])
            unpaid = float(t.get("unpaid") or 0)
            rows.append({
                "tran_id": str(t["id"]), "tranid": t["tranid"], "tran_type": t["type"],
                "type_name": TYPE_NAMES[t["type"]], "trandate": t["trandate"], "duedate": t.get("duedate"),
                "entity": t.get("entity"), "entity_name": NAMES.get(t.get("entity")),
                "status_name": "Open" if unpaid else "Paid In Full", "status_id": "open",
                "currency": t["currency"], "exchangerate": t["exchangerate"], "foreigntotal": total,
                "foreignamountunpaid": unpaid, "memo": t.get("memo"),
                "createddate": t["trandate"] + "T09:00:00", "lastmodifieddate": t["lastmodified"]})
        return sorted(rows, key=lambda r: int(r["tran_id"]))

    def aging(self, sql):
        kind = re.search(r"t\.type = '(\w+)'", sql).group(1)
        sub, book = self._scope(sql)
        assert book == "1" and "t.voided = 'F'" in sql and "tl.mainline = 'T'" in sql
        rows = []
        for t in self.transactions:
            main = [ln for ln in t["lines"] if ln["mainline"]]
            if t["type"] != kind or not t.get("unpaid") or not main or (sub and main[0]["sub"] != sub):
                continue
            rows.append({"tran_id": str(t["id"]), "tranid": t["tranid"], "trandate": t["trandate"],
                         "duedate": t["duedate"], "entity": t["entity"], "entity_name": NAMES[t["entity"]],
                         "amount": float(main[0]["debit"] - main[0]["credit"]),
                         "amountunpaid": float(t["unpaid"])})
        return rows


def make_client(fake, auth=None, **kw):
    http = httpx.Client(transport=httpx.MockTransport(fake))
    auth = auth or make_auth(fake)
    if auth.login(ACCOUNT) is None:
        auth.exchange_code(ACCOUNT, "code-1", "verifier-" + "x" * 40, REDIRECT, company=ACCOUNT)
    return NetSuiteClient(ACCOUNT, auth, http, limiter=RateLimiter(per_minute=10**6, per_second=10**6),
                          sleep=kw.pop("sleep", lambda s: None), **kw)


def make_auth(fake, **kw):
    return NetSuiteAuth("client-id", MemorySecretStore(), httpx.Client(transport=httpx.MockTransport(fake)), **kw)


@pytest.fixture
def fake():
    return FakeNetSuite()


@pytest.fixture
def client(fake):
    return make_client(fake)


@pytest.fixture
def connector(client):
    return NetSuiteConnector(client, subsidiary_id="1")


@pytest.fixture
def store(tmp_path):
    return SnapshotStore(tmp_path / "storage")


def cell(store, tenant, report, label, column):
    rows = store.sql(tenant, "SELECT value_amount FROM report_cells WHERE report_name = ? AND row_label = ? "
                             "AND column_title = ?", [report, label, column]).to_pylist()
    assert len(rows) == 1, (report, label, column, rows)
    return rows[0]["value_amount"]


def ledger_queries(fake):
    return [sql for sql, _, _ in fake.queries if "AS line_id" in sql]


# -- login ------------------------------------------------------------------------------------


def test_authorize_url_uses_the_account_domain_and_pkce():
    url = authorize_url("1234567_sb1", "client-id", REDIRECT, "v1." + "n" * 32 + ".8765", "challenge")
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "1234567-sb1.app.netsuite.com",
                                                        "/app/login/oauth2/authorize.nl")
    assert query["code_challenge_method"] == "S256" and query["code_challenge"] == "challenge"
    assert query["scope"] == "rest_webservices" and query["response_type"] == "code"


def test_authorize_url_refuses_http_redirects_and_short_states():
    with pytest.raises(NetSuiteAuthError, match="http"):
        authorize_url(ACCOUNT, "client-id", "http://127.0.0.1:8765/oauth/netsuite/callback", "s" * 30, "c")
    with pytest.raises(NetSuiteAuthError, match="state"):
        authorize_url(ACCOUNT, "client-id", REDIRECT, "short", "c")
    assert "yoraito%3A%2F%2Foauth" in authorize_url(ACCOUNT, "client-id", "yoraito://oauth/netsuite", "s" * 30, "c")


@pytest.mark.parametrize("bad", ["", "1234567.evil.com", "evil.com/x", "123 456", "1234567_SB1.x", "a@b",
                                 "1234567-sb1", "x" * 40])
def test_bad_account_ids_are_refused_before_any_request(fake, bad):
    with pytest.raises(NetSuiteAuthError, match="account id"):
        normalize_account_id(bad)
    auth = make_auth(fake)
    with pytest.raises(NetSuiteAuthError):
        auth.exchange_code(bad, "code", "v" * 43, REDIRECT)
    with pytest.raises(NetSuiteAuthError):
        NetSuiteClient(bad, auth, httpx.Client(transport=httpx.MockTransport(fake)))
    assert fake.token_posts == [] and fake.queries == []


def test_sandbox_and_release_preview_domains():
    assert domain_label("1234567_SB1") == "1234567-sb1"
    assert domain_label("1234567_rp") == "1234567-rp"
    assert domain_label("TSTDRV123") == "tstdrv123"


def test_code_exchange_at_the_account_token_endpoint_as_a_public_client(fake):
    auth = make_auth(fake)
    login = auth.exchange_code(ACCOUNT, "code-1", "v" * 43, REDIRECT, company="1234567_sb1")
    host, path, form, headers = fake.token_posts[0]
    assert (host, path) == (HOST, "/services/rest/auth/oauth2/v1/token")
    assert form == {"grant_type": "authorization_code", "code": "code-1", "redirect_uri": REDIRECT,
                    "code_verifier": "v" * 43, "client_id": "client-id"}
    assert "authorization" not in headers  # public client: no secret, no Basic header
    assert (login.account_id, login.client_type, login.role, login.entity) == (ACCOUNT, "public", "3", "7")
    assert 47 * 3600 < login.refresh_expires_at - time.time() <= 48 * 3600  # from the refresh token's exp
    stored = auth.store.get(f"netsuite:{ACCOUNT}:login")
    assert json.loads(stored)["refresh_token"] == login.refresh_token
    assert auth.access_token(ACCOUNT) not in stored  # access tokens stay in memory
    assert len(fake.token_posts) == 1


def test_a_code_for_another_account_is_refused_before_sending(fake):
    with pytest.raises(NetSuiteAuthError, match="7654321"):
        make_auth(fake).exchange_code(ACCOUNT, "code-1", "v" * 43, REDIRECT, company="7654321")
    assert fake.token_posts == []


def test_refresh_rotates_the_public_refresh_token(fake):
    auth = make_auth(fake)
    first = auth.exchange_code(ACCOUNT, "code-1", "v" * 43, REDIRECT)
    auth.invalidate_access(ACCOUNT)
    auth.access_token(ACCOUNT)
    _, _, form, _ = fake.token_posts[-1]
    assert form["grant_type"] == "refresh_token" and form["refresh_token"] == first.refresh_token
    assert form["client_id"] == "client-id"
    assert auth.login(ACCOUNT).refresh_token not in (first.refresh_token, "")


def test_confidential_client_uses_basic_auth_and_keeps_an_unrotated_refresh_token(fake):
    auth = make_auth(fake, client_secret="secret")
    first = auth.exchange_code(ACCOUNT, "code-1", "v" * 43, REDIRECT)
    fake.rotate = False
    auth.invalidate_access(ACCOUNT)
    auth.access_token(ACCOUNT)
    _, _, form, headers = fake.token_posts[-1]
    assert headers["authorization"] == "Basic " + base64.b64encode(b"client-id:secret").decode()
    assert "client_id" not in form
    assert auth.login(ACCOUNT).refresh_token == first.refresh_token
    assert auth.login(ACCOUNT).client_type == "confidential"


def test_expired_and_spent_refresh_tokens_ask_to_connect_again(fake):
    auth = make_auth(fake)
    auth.exchange_code(ACCOUNT, "code-1", "v" * 43, REDIRECT)
    login = auth.login(ACCOUNT)
    login.refresh_token = "spent"
    auth._save(login)
    auth.invalidate_access(ACCOUNT)
    with pytest.raises(NetSuiteAuthError, match="connect again"):
        auth.access_token(ACCOUNT)
    login.refresh_expires_at = time.time() - 1
    auth._save(login)
    posts = len(fake.token_posts)
    with pytest.raises(NetSuiteAuthError, match="expired"):
        auth.access_token(ACCOUNT)
    assert len(fake.token_posts) == posts


def test_revoke_sends_the_refresh_token_and_forgets_the_login(fake):
    auth = make_auth(fake)
    login = auth.exchange_code(ACCOUNT, "code-1", "v" * 43, REDIRECT)
    auth.revoke(ACCOUNT)
    host, path, form, _ = fake.token_posts[-1]
    assert (host, path, form["token"]) == (HOST, "/services/rest/auth/oauth2/v1/revoke", login.refresh_token)
    assert auth.login(ACCOUNT) is None


# -- client -----------------------------------------------------------------------------------


def test_suiteql_pages_by_offset_and_strips_links(fake):
    client = make_client(fake, page_size=2)
    rows = client.all("SELECT * FROM account ORDER BY id")
    assert [r["id"] for r in rows] == [a["id"] for a in ACCOUNTS]
    assert [(limit, offset) for _, limit, offset in fake.queries] == [(2, 0), (2, 2), (2, 4), (2, 6), (2, 8)]
    assert all("links" not in r for r in rows)


def test_result_keys_are_lower_cased(client):
    period = client.all("SELECT id FROM accountingperiod ORDER BY id")[0]
    assert period["id"] == "2025" and "ID" not in period


def test_offset_must_divide_by_limit(client):
    with pytest.raises(ValueError):
        client.page("SELECT id FROM account ORDER BY id", 3, 4)


def test_401_refreshes_once(fake, client):
    posts = len(fake.token_posts)
    fake.fail_next = [httpx.Response(401, json={"status": 401, "o:errorDetails": [
        {"detail": "Invalid login attempt.", "o:errorCode": "INVALID_LOGIN"}]})]
    assert client.all("SELECT * FROM currency ORDER BY id")
    assert len(fake.token_posts) == posts + 1
    fake.fail_next = [httpx.Response(401, json={"status": 401, "o:errorDetails": [
        {"detail": "Invalid login attempt.", "o:errorCode": "INVALID_LOGIN"}]}) for _ in range(2)]
    with pytest.raises(NetSuiteError) as err:
        client.all("SELECT * FROM currency ORDER BY id")
    assert err.value.status == 401 and err.value.code == "INVALID_LOGIN"


def test_429_and_5xx_back_off_and_retry(fake):
    waits = []
    client = make_client(fake, sleep=waits.append)
    concurrency = {"status": 429, "o:errorDetails": [{"detail": "Concurrent request limit exceeded. Request blocked.",
                                                      "o:errorCode": "CONCURRENCY_LIMIT_EXCEEDED"}]}
    fake.fail_next = [httpx.Response(429, json=concurrency), httpx.Response(429, headers={"Retry-After": "7"},
                                                                             json=concurrency),
                      httpx.Response(500, json={"status": 500, "o:errorDetails": [
                          {"detail": "An unexpected error occurred.", "o:errorCode": "UNEXPECTED_ERROR"}]})]
    assert client.all("SELECT * FROM currency ORDER BY id")
    assert waits == [2, 7.0, 8]


def test_errors_carry_the_netsuite_code(fake, client):
    with pytest.raises(NetSuiteError) as err:
        client.all("SELECT nonsense FROM nowhere ORDER BY id")
    assert err.value.status == 400 and err.value.code == "INVALID_PARAMETER"


def test_queries_over_the_row_cap_are_refused(fake):
    client = make_client(fake, max_results=5)
    with pytest.raises(SuiteQLTooManyResults):
        client.all("SELECT * FROM account ORDER BY id")


# -- connector ----------------------------------------------------------------------------------


def test_meets_the_connector_interface(connector):
    assert isinstance(connector, Connector)
    assert connector.provider == "netsuite" and connector.account_id == ACCOUNT
    assert connector.tenant_id == TENANT


def test_account_types_map_to_classifications():
    expected = {
        "Bank": "Asset", "AcctRec": "Asset", "OthCurrAsset": "Asset", "FixedAsset": "Asset", "OthAsset": "Asset",
        "UnbilledRec": "Asset", "DeferExpense": "Asset", "AcctPay": "Liability", "CredCard": "Liability",
        "OthCurrLiab": "Liability", "LongTermLiab": "Liability", "DeferRevenue": "Liability", "Equity": "Equity",
        "Income": "Revenue", "OthIncome": "Revenue", "COGS": "Expense", "Expense": "Expense", "OthExpense": "Expense",
        "Stat": None, "NonPosting": None, "SomeNewAsset": "Asset", "INCOME": "Revenue",
    }
    assert {t: classification(t) for t in expected} == expected


def test_company_settings_for_a_subsidiary(connector):
    settings = connector.company_settings()
    assert settings.name == "Parent Co" and settings.home_currency == "USD"
    assert settings.fiscal_year_start_month == 4  # FY periods start in April
    assert settings.multicurrency and settings.class_tracking and settings.location_tracking


def test_connections_list_each_subsidiary_but_not_eliminations(client):
    assert connections(client) == [
        {"subsidiary_id": "1", "name": "Parent Co", "tenant_id": f"netsuite-{ACCOUNT}-1"},
        {"subsidiary_id": "2", "name": "UK Ltd", "tenant_id": f"netsuite-{ACCOUNT}-2"},
    ]


def test_oneworld_needs_a_subsidiary(client):
    with pytest.raises(ValueError, match="OneWorld"):
        NetSuiteConnector(client).company_settings()


def test_ledger_rows_and_signs(fake, connector, store):
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert {"Accrual.2025-06", "Accrual.2025-07", "Accrual.2025-08"} <= set(result["general_ledger"])
    assert "Accrual.2026-11" not in result["general_ledger"]
    lines = store.sql(TENANT, "SELECT * FROM general_ledger ORDER BY transaction_id, line_item_id").to_pylist()
    assert len(lines) == 12  # no statistical, non-posting, other-subsidiary, second-book or later lines
    assert sum(r["debit"] for r in lines) == sum(r["credit"] for r in lines) == Decimal(12500)
    by_line = {r["line_item_id"]: r for r in lines}
    ar, sales = by_line["104:0"], by_line["104:1"]
    assert (ar["debit"], ar["credit"], ar["amount"]) == (Decimal(5000), 0, Decimal(5000))
    assert (sales["debit"], sales["credit"], sales["amount"]) == (0, Decimal(5000), Decimal(-5000))
    assert ar["account_classification"] == "Asset" and sales["account_classification"] == "Revenue"
    assert (ar["currency"], ar["transaction_currency"], ar["exchange_rate"]) == ("USD", "EUR", Decimal("1.1"))
    assert (ar["transaction_type"], ar["doc_number"], ar["contact_type"], ar["contact_name"]) == \
        ("Invoice", "INV-2", "Customer", "Acme")
    assert ar["source_ref"] == "netsuite:invoice/104#line=0&account=2"
    assert (sales["class_id"], sales["class_name"]) == ("11", "East")
    rent = by_line["106:1"]
    assert (rent["account_name"], rent["account_code"], rent["account_type"]) == ("Rent", "6000", "Expense")
    assert (rent["location_name"], rent["memo"], rent["is_adjustment"]) == ("HQ", "October rent", False)
    assert all("tal.accountingbook = 1" in sql and "tl.subsidiary = 1" in sql for sql in ledger_queries(fake))
    assert any("2026-10 (2)" in n and "posting period" in n for n in result["notes"])
    invoice = store.sql(TENANT, "SELECT * FROM documents WHERE document_number = 'INV-2'").to_pylist()[0]
    assert (invoice["document_type"], invoice["total"], invoice["amount_due"]) == \
        ("Invoice", Decimal("5500.0000"), Decimal("5500.0000"))


def test_trial_balance_balances_with_earlier_years_in_retained_earnings(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    rows = {r["account_id"]: r for r in store.sql(TENANT, "SELECT * FROM trial_balance").to_pylist()}
    net = {a: r["debit"] - r["credit"] for a, r in rows.items()}
    assert net == {"1": 3500, "2": 5000, "3": -2000, "4": -3000, "5": -5000, "6": 2000, "7": 500,
                   "retained-earnings": -1000}
    assert sum(r["debit"] for r in rows.values()) == sum(r["credit"] for r in rows.values()) == Decimal(11000)
    assert rows["5"]["classification"] == "Revenue" and rows["5"]["currency"] == "USD"


def test_profit_and_loss_and_balance_sheet_by_month(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, TENANT, "ProfitAndLoss", "Sales", "Sep 2026") == 5000
    assert cell(store, TENANT, "ProfitAndLoss", "Cost of Goods Sold", "Oct 2026") == 2000
    assert cell(store, TENANT, "ProfitAndLoss", "Net Income", "Oct 2026") == -2500
    assert cell(store, TENANT, "ProfitAndLoss", "Net Income", "Total") == 2500
    assert cell(store, TENANT, "BalanceSheet", "Total Assets", "Oct 2026") == 8500
    assert cell(store, TENANT, "BalanceSheet", "Retained Earnings", "Oct 2026") == 1000
    for month in ("Apr 2026", "Sep 2026", "Oct 2026"):
        assert cell(store, TENANT, "BalanceSheet", "Total Assets", month) == \
            cell(store, TENANT, "BalanceSheet", "Total Liabilities and Equity", month)


def test_aging_from_open_invoices_and_bills(fake, connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, TENANT, "AgedReceivables", "Acme", "1 - 30") == 5000  # due 5 Oct, 26 days
    assert cell(store, TENANT, "AgedReceivables", "Acme", "Current") == 700  # due 3 Dec
    assert cell(store, TENANT, "AgedReceivables", "TOTAL", "Total") == 5700
    assert cell(store, TENANT, "AgedPayables", "Supplier Co", "1 - 30") == 2000
    assert cell(store, TENANT, "AgedPayableDetail", "Supplier Co", "Open Balance") == 2000
    num = store.sql(TENANT, "SELECT value_text FROM report_cells WHERE report_name = 'AgedReceivableDetail' "
                            "AND row_label = 'Acme' AND column_title = 'Num' ORDER BY value_text").to_pylist()
    assert [r["value_text"] for r in num] == ["INV-2", "INV-3"]
    aging = [sql for sql, _, _ in fake.queries if "amountunpaid <> 0" in sql]
    assert len(aging) == 2 and all("tl.subsidiary = 1" in sql for sql in aging)


def test_budgets_from_budgets_and_budgetsmachine(fake, connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    rows = store.sql(TENANT, "SELECT * FROM budget ORDER BY budget_id, period_date, account_id").to_pylist()
    assert len(rows) == 4  # the other subsidiary's and the second book's are not this tenant's
    assert {r["account_id"] for r in rows} == {"5", "7"}
    assert {r["budget_id"] for r in rows} == {"netsuite-2026-1-1-0-0-0-0"}
    assert rows[0]["budget_name"] == "FY 2026 Budget" and rows[0]["entry_type"] == "Monthly"
    assert rows[0]["active"] is True and rows[0]["source_system"] == "netsuite"
    assert [(r["period_date"].isoformat(), r["account_id"], float(r["amount"])) for r in rows] == [
        ("2026-04-01", "5", 10000.0), ("2026-04-01", "7", 300.0), ("2026-05-01", "5", 12000.0),
        ("2026-06-01", "5", 15000.0)]
    budget_sql = [sql for sql, _, _ in fake.queries if "FROM budgets b" in sql][0]
    assert "(b.subsidiary IS NULL OR b.subsidiary = 1)" in budget_sql
    assert "(b.accountingbook IS NULL OR b.accountingbook = 1)" in budget_sql


def test_a_role_without_set_up_budgets_still_syncs(fake, connector, store):
    original = fake.answer

    def answer(sql):
        if "FROM budgets b" in sql:
            raise LookupError("Permission violation: Transactions - Set Up Budgets")
        return original(sql)

    fake.answer = answer
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert result["budget"] is None
    assert any("Transactions - Set Up Budgets" in note for note in result["notes"])
    assert store.current(TENANT, "general_ledger") is not None


def test_changed_months_catches_edits_moves_and_deletions(fake, connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    trans = {t["id"]: t for t in fake.transactions}
    trans[106].update(trandate="2026-09-28", period="202609", lastmodified="2026-11-04 09:00:00")  # moved
    fake.transactions = [t for t in fake.transactions if t["id"] != 102]  # deleted
    now = datetime(2026, 11, 5, 8, tzinfo=timezone.utc)
    months = connector.changed_months(store, datetime(2026, 11, 1, tzinfo=timezone.utc), now)
    # 2026-09/10: the moved cheque's new and old months; 2025-07: the deleted invoice;
    # 2026-11: a month NetSuite has and the store does not.
    assert months == {"2025-07", "2026-09", "2026-10", "2026-11"}
    changed_sql = [sql for sql, _, _ in fake.queries if "lastmodifieddate >=" in sql][0]
    assert "TO_DATE('2026-10-31 00:00:00'" in changed_sql and "tl.subsidiary = 1" in changed_sql

    connector.pull_recent(store, months, date(2026, 4, 1), now.date(), now.date())
    assert store.sql(TENANT, "SELECT count(*) AS n FROM general_ledger WHERE transaction_id = '102'"
                     ).to_pylist() == [{"n": 0}]
    moved = store.sql(TENANT, "SELECT DISTINCT transaction_date AS d FROM general_ledger WHERE transaction_id = '106'"
                      ).to_pylist()
    assert moved == [{"d": date(2026, 9, 28)}]
    tb = store.sql(TENANT, "SELECT sum(debit) AS d, sum(credit) AS c FROM trial_balance").to_pylist()[0]
    assert tb["d"] == tb["c"]
    assert connector.changed_months(store, datetime(2026, 11, 6, tzinfo=timezone.utc), now) == set()


def test_changed_months_needs_a_stored_ledger(connector, store):
    with pytest.raises(FullSyncRequired):
        connector.changed_months(store, datetime(2026, 11, 1, tzinfo=timezone.utc), datetime.now(timezone.utc))


def test_oneworld_subsidiary_is_its_own_tenant_in_its_own_currency(fake, client, store):
    uk = NetSuiteConnector(client, subsidiary_id="2")
    assert uk.tenant_id == f"netsuite-{ACCOUNT}-2"
    settings = uk.company_settings()
    assert (settings.name, settings.home_currency) == ("UK Ltd", "GBP")
    uk.pull_all(store, date(2026, 4, 1), AS_OF)
    lines = store.sql(uk.tenant_id, "SELECT * FROM general_ledger").to_pylist()
    assert {r["transaction_id"] for r in lines} == {"201"}
    assert {r["currency"] for r in lines} == {"GBP"}
    tb = store.sql(uk.tenant_id, "SELECT sum(debit) AS d, sum(credit) AS c FROM trial_balance").to_pylist()[0]
    assert tb["d"] == tb["c"] == Decimal(800)
    financial = [sql for sql, _, _ in fake.queries
                 if any(k in sql for k in ("AS line_id", "AS ym", "amountunpaid", "lastmodifieddate"))
                 and "AS type_name" not in sql]
    assert financial and all("tl.subsidiary = 2" in sql for sql in financial)
    documents = [sql for sql, _, _ in fake.queries if "AS type_name" in sql]
    assert documents and all("tl.subsidiary = 2" in sql for sql in documents)
    found = store.sql(uk.tenant_id, "SELECT * FROM documents").to_pylist()
    assert [(r["document_number"], r["document_type"]) for r in found] == [("JE-UK", "Journal")]
    assert store.tenants() == [uk.tenant_id]  # nothing written to the parent's tenant


def test_without_oneworld_the_account_is_one_tenant(store):
    fake = FakeNetSuite(oneworld=False)
    connector = NetSuiteConnector(make_client(fake), company_name="Maple Inc")
    assert connector.tenant_id == f"netsuite-{ACCOUNT}"
    settings = connector.company_settings()
    assert (settings.name, settings.home_currency) == ("Maple Inc", "USD")
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert not any("subsidiary" in sql for sql in ledger_queries(fake))
    tb = store.sql(connector.tenant_id, "SELECT sum(debit) AS d, sum(credit) AS c FROM trial_balance").to_pylist()[0]
    assert tb["d"] == tb["c"] == Decimal(11000)


def test_a_line_seen_twice_stops_the_pull(store):
    fake = FakeNetSuite(oneworld=False, books_readable=False)  # Multi-Book, but no primary book known
    connector = NetSuiteConnector(make_client(fake))
    with pytest.raises(NetSuiteError, match="twice"):
        connector.pull_general_ledger(store, date(2026, 4, 1), AS_OF)


def test_a_range_over_the_row_cap_is_split(store, tmp_path):
    fake = FakeNetSuite()
    connector = NetSuiteConnector(make_client(fake, page_size=1), subsidiary_id="1")
    connector.company_settings()  # settings and name lists first, at the normal cap
    connector.accounts()
    connector.client.max_results = 3
    connector.pull_general_ledger(store, date(2026, 10, 1), AS_OF)
    # Four October lines, three a query at most: the month, then its two halves.
    october = list(dict.fromkeys(sql for sql in ledger_queries(fake) if "2026-10" in sql))
    assert [re.findall(r"\d{4}-\d{2}-\d{2}", sql) for sql in october] == [
        ["2026-10-01", "2026-10-31"], ["2026-10-01", "2026-10-16"], ["2026-10-17", "2026-10-31"]]
    reference = SnapshotStore(tmp_path / "reference")
    NetSuiteConnector(make_client(FakeNetSuite()), subsidiary_id="1").pull_general_ledger(
        reference, date(2026, 10, 1), AS_OF)
    query = "SELECT line_item_id, debit, credit FROM general_ledger ORDER BY line_item_id"
    split = store.sql(TENANT, query).to_pylist()
    assert len(split) == 4 and split == reference.sql(TENANT, query).to_pylist()


def test_master_data(connector, store):
    result = connector.pull_master_data(store)
    assert set(result) == {"Account", "Customer", "Vendor", "Item", "Currency", "Subsidiary", "AccountingPeriod",
                           "Class", "Location"}
    assert any("Employee list could not be read" in note for note in connector.notes)
    rows = {(r["entity_type"], r["entity_id"]): r for r in store.sql(TENANT, "SELECT * FROM master_data").to_pylist()}
    assert rows[("Account", "9")]["active"] is False and rows[("Account", "1")]["code"] == "1000"
    assert rows[("Customer", "201")]["name"] == "Acme" and rows[("Currency", "2")]["code"] == "GBP"
    assert rows[("Subsidiary", "2")]["parent_id"] == "1"


def test_cash_basis_is_refused(connector, store):
    with pytest.raises(ValueError, match="accrual"):
        connector.pull_general_ledger(store, date(2026, 4, 1), AS_OF, basis="Cash")
