"""Sage Accounting connector against a fake Sage that answers in the shapes Sage
documents: the authentication, multi-business, pagination, filtering and
response-code guides and the v3.1 Swagger file (developer.sage.com/accounting,
checked 11 Nov 2026 through Wayback Machine copies), and, for /trial_balance,
/businesses/{id} and /user, the community copy of Sage's OpenAPI file."""

import copy
import json
import math
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest

from yoraito_core.connectors.base import Connector, FullSyncRequired
from yoraito_core.connectors.sage.auth import (
    APP_ENTRY, SageAuth, SageAuthError, authorize_url, load_app, save_app,
)
from yoraito_core.connectors.sage.client import (
    SageClient, SageNotPermitted, SageRateLimited, SageWrongBusiness, businesses, choose_business,
)
from yoraito_core.connectors.sage.connector import SageConnector, month_runs
from yoraito_core.connectors.sage.reports import (
    account_info, classification, fiscal_year_start, ledger_rows,
)
from yoraito_core.ratelimit import RateLimiter
from yoraito_core.secretstore import MemorySecretStore
from yoraito_core.storage import SnapshotStore

BUSINESS = "0d40342d0287cd6b13555c54afca6c90"  # ids from the multi-business guide
OTHER_BUSINESS = "49c196153fb1524b7d888cece84e8b12"
TENANT = f"sage-{BUSINESS}"
AS_OF = date(2026, 10, 31)
REDIRECT = "http://localhost:8765/oauth/sage/callback"


def ref(kind, key, name=None):
    return {"id": key, "displayed_as": name or key, "$path": f"/{kind}/{key}"}


def account(key, code, name, group, kind):
    return {"id": key, "displayed_as": f"{name} ({code})", "$path": f"/ledger_accounts/{key}", "name": name,
            "display_name": name, "nominal_code": code, "included_in_chart": True,
            "ledger_account_group": {"id": group, "displayed_as": group.title()} if group else None,
            "ledger_account_type": ref("ledger_account_types", kind, kind.replace("_", " ").title()),
            "ledger_account_classification": None, "updated_at": "2025-04-01T09:00:00Z"}


ACCOUNTS = [
    account("la-bank", 1200, "Current", "ASSET", "BANK"),
    account("la-debtors", 1100, "Trade Debtors", "ASSET", "CURRENT_ASSETS"),
    account("la-creditors", 2100, "Trade Creditors", "LIABILITY", "CURRENT_LIABILITY"),
    account("la-capital", 3000, "Capital introduced", "EQUITY", "EQUITY"),
    account("la-sales", 4000, "Sales Type A", "INCOME", "SALES"),
    account("la-cos", 5000, "Cost of sales - goods", "EXPENSE", "DIRECT_EXPENSES"),
    account("la-rent", 7100, "Rent", None, "OVERHEADS"),  # no group: the type decides
]
NAMES = {a["id"]: a["displayed_as"] for a in ACCOUNTS}
OLD = "2026-10-01T09:00:00Z"

# (id, date, type, reference, contact, [(account, debit, credit)], deleted)
TRANSACTIONS = [
    ("t-capital", "2025-05-10", "JOURNAL", "JNL-1", None, [("la-bank", "10000.0", "0.0"), ("la-capital", "0.0", "10000.0")]),
    ("t-inv0", "2025-06-15", "SALES_INVOICE", "SI-0", "cust-1", [("la-debtors", "1200.0", "0.0"), ("la-sales", "0.0", "1200.0")]),
    ("t-rcpt0", "2025-07-01", "CUSTOMER_RECEIPT", "R-0", "cust-1", [("la-bank", "1200.0", "0.0"), ("la-debtors", "0.0", "1200.0")]),
    ("t-rent0", "2025-08-01", "OTHER_PAYMENT", "RENT-0", None, [("la-rent", "300.0", "0.0"), ("la-bank", "0.0", "300.0")]),
    ("t-inv1", "2026-04-20", "SALES_INVOICE", "SI-1", "cust-1", [("la-debtors", "2400.0", "0.0"), ("la-sales", "0.0", "2400.0")]),
    ("t-pinv1", "2026-05-03", "PURCHASE_INVOICE", "PI-1", "supp-1", [("la-cos", "800.0", "0.0"), ("la-creditors", "0.0", "800.0")]),
    ("t-rent1", "2026-09-30", "OTHER_PAYMENT", "RENT-1", None, [("la-rent", "500.0", "0.0"), ("la-bank", "0.0", "500.0")]),
    ("t-dead", "2026-10-05", "JOURNAL", "JNL-X", None, [("la-rent", "999.0", "0.0"), ("la-bank", "0.0", "999.0")]),
    ("t-inv2", "2026-10-12", "SALES_INVOICE", "SI-2", "cust-1", [("la-debtors", "600.0", "0.0"), ("la-sales", "0.0", "600.0"),
                                                                ("la-sales", "0.0", "999.0")]),  # a deleted entry
    # A credit note whose debtors credit Sage sends as a negative debit.
    ("t-cn1", "2026-10-20", "SALES_CREDIT_NOTE", "SCN-1", "cust-1", [("la-sales", 100, 0), ("la-debtors", -100, 0)]),
    ("t-late", "2026-11-02", "SALES_INVOICE", "SI-3", "cust-1", [("la-debtors", "700.0", "0.0"), ("la-sales", "0.0", "700.0")]),
]
DELETED_TRANSACTIONS = {"t-dead"}
DELETED_ENTRIES = {"t-inv2-2"}

CONTACTS = {"cust-1": "Acme Ltd", "cust-2": "Globex Inc", "supp-1": "Supplier Co"}


def invoice(key, number, contact, day, due, total, outstanding, status, **extra):
    return {"id": key, "displayed_as": number, "$path": f"/sales_invoices/{key}", "invoice_number": number,
            "contact": ref("contacts", contact, CONTACTS[contact]), "contact_name": CONTACTS[contact],
            "date": day, "due_date": due, "total_amount": total, "outstanding_amount": outstanding,
            "currency": ref("currencies", extra.pop("currency", "GBP")), "status": ref("artefact_statuses", status),
            "base_currency_total_amount": extra.pop("base_total", total),
            "base_currency_outstanding_amount": extra.pop("base_outstanding", outstanding), **extra}


SALES_INVOICES = [
    invoice("si-0", "SI-0", "cust-1", "2025-06-15", "2025-07-15", 1200.0, 0.0, "PAID"),
    invoice("si-1", "SI-1", "cust-1", "2026-04-20", "2026-05-20", 2400.0, 2400.0, "UNPAID"),
    invoice("si-2", "SI-2", "cust-1", "2026-10-12", "2026-11-11", 600.0, 600.0, "UNPAID"),
    invoice("si-d", "SI-D", "cust-1", "2026-10-01", "2026-10-31", 500.0, 500.0, "DRAFT"),
    invoice("si-v", "SI-V", "cust-1", "2026-09-01", "2026-09-30", 250.0, 250.0, "VOID"),
    # Dollars, part paid, no base-currency outstanding amount: 800 * 500 / 1000 in pounds.
    invoice("si-usd", "SI-USD", "cust-2", "2026-08-16", "2026-09-15", 1000.0, 500.0, "PART_PAID", currency="USD",
            base_total=800.0, base_outstanding=None),
]
PURCHASE_INVOICES = [
    {**invoice("pi-1", "", "supp-1", "2026-05-03", "2026-06-02", 800.0, 800.0, "UNPAID"), "invoice_number": None,
     "vendor_reference": "SUP-77", "reference": "PI-1"},
    {**invoice("pi-2", "", "supp-1", "2026-10-01", "2026-10-25", 50.0, 50.0, "DISPUTED"), "invoice_number": None,
     "vendor_reference": "SUP-80", "reference": "PI-2"},
]


def stamp(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class FakeSage:
    """Routes Sage's OAuth and API v3.1 calls; records what was asked."""

    page_cap = 3  # smaller than items_per_page, so every list pages

    def __init__(self):
        self.transactions = [dict(zip(("id", "date", "type", "reference", "contact", "lines"), t),
                                  deleted=t[0] in DELETED_TRANSACTIONS, updated_at=OLD) for t in copy.deepcopy(TRANSACTIONS)]
        self.financial = {"$path": "/financial_settings", "year_end_date": "2027-03-31", "accounting_type": "accrual",
                          "accounts_start_date": "2025-04-01", "base_currency": ref("currencies", "GBP", "Pound Sterling (GBP)"),
                          "multi_currency_enabled": True, "updated_at": "2025-04-01T09:00:00Z"}
        self.calls = []          # (path, params, headers)
        self.token_posts = []    # form dicts
        self.revoked = []
        self.fail_next = []      # API responses to return before the normal answer
        self.issued = 0
        self.spent = set()       # refresh tokens already used: Sage rotates them
        self.answer_for = None   # serve another business than asked
        self.tb_status = 200
        self.tb_skew = {}
        self.forbidden = {"services"}

    # -- OAuth ----------------------------------------------------------------------------------

    def tokens(self):
        self.issued += 1
        return {"access_token": f"at-{self.issued}", "scope": "readonly", "token_type": "bearer", "expires_in": 300,
                "refresh_token": f"rt-{self.issued}", "refresh_token_expires_in": 2678400,
                "requested_by_id": "c3c32d1c-41ba-483f-a3ff-49fdb57b9c38"}

    def oauth(self, request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if request.url.path == "/revoke":
            self.revoked.append(form)
            return httpx.Response(200, json={"success": "ok"})
        self.token_posts.append(form)
        if form.get("client_secret") != "app-secret":
            return httpx.Response(400, json={"error": "invalid_client", "error_description": "bad client"})
        if form["grant_type"] == "authorization_code":
            if form["code"] == "expired":
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "code expired"})
            return httpx.Response(200, json=self.tokens())
        token = form["refresh_token"]
        if token in self.spent or token.startswith("bad"):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "refresh token is invalid"})
        self.spent.add(token)
        return httpx.Response(200, json=self.tokens())

    # -- data -----------------------------------------------------------------------------------

    def entries(self):
        out = []
        for t in self.transactions:
            for i, (acc, debit, credit) in enumerate(t["lines"]):
                key = f"{t['id']}-{i}"
                out.append({"id": key, "displayed_as": t["reference"], "$path": f"/ledger_entries/{key}",
                            "date": t["date"], "debit": debit, "credit": credit,
                            "ledger_account": ref("ledger_accounts", acc, NAMES[acc]),
                            "transaction": ref("transactions", t["id"], t["reference"]),
                            "contact": ref("contacts", t["contact"], CONTACTS[t["contact"]]) if t["contact"] else None,
                            "deleted": key in DELETED_ENTRIES, "description": t["reference"],
                            "created_at": "2026-01-01T00:00:00Z", "updated_at": t["updated_at"]})
        return out

    def transaction_records(self):
        return [{"id": t["id"], "displayed_as": t["reference"], "$path": f"/transactions/{t['id']}", "date": t["date"],
                 "reference": t["reference"], "deleted": t["deleted"], "updated_at": t["updated_at"],
                 "transaction_type": ref("transaction_types", t["type"]),
                 "contact": ref("contacts", t["contact"], CONTACTS[t["contact"]]) if t["contact"] else None,
                 "total": 0.0} for t in self.transactions]

    def trial_balance(self, params):
        start, end = params["from_date"], params["to_date"]
        live = {t["id"] for t in self.transactions if not t["deleted"]}
        nets = {a["id"]: [Decimal(0), Decimal(0)] for a in ACCOUNTS}  # opening, movement
        for e in self.entries():
            if e["deleted"] or e["transaction"]["id"] not in live or e["date"] > end:
                continue
            net = Decimal(str(e["debit"])) - Decimal(str(e["credit"]))
            nets[e["ledger_account"]["id"]][0 if e["date"] < start else 1] += net
        def side(v):
            return {"debit": f"{max(v, 0):.2f}", "credit": f"{max(-v, 0):.2f}"}
        rows = []
        for a in ACCOUNTS:
            opening, moved = nets[a["id"]]
            moved += Decimal(self.tb_skew.get(a["id"], 0))
            rows.append({"id": a["id"], "displayed_as": a["displayed_as"], "$path": a["$path"],
                         "opening_balance": side(opening), "closing_balance": side(opening + moved), **side(moved)})
        return {"from_date": start, "to_date": end, "ledger_accounts": rows}

    @staticmethod
    def window(records, params, field="date"):
        out = [r for r in records if (not params.get("from_date") or r[field] >= params["from_date"])
               and (not params.get("to_date") or r[field] <= params["to_date"])]
        if params.get("updated_or_created_since"):
            since = stamp(params["updated_or_created_since"])
            out = [r for r in out if stamp(r["updated_at"]) >= since]
        return out

    def page(self, name, items, params):
        per = min(int(params.get("items_per_page", 20)), self.page_cap)
        pages = max(1, math.ceil(len(items) / per))
        number = min(int(params.get("page", 1)), pages)  # past the end, Sage returns the last page
        return {"$total": len(items), "$page": number,
                "$next": f"/{name}?page={number + 1}&items_per_page={per}" if number < pages else None,
                "$back": f"/{name}?page={number - 1}&items_per_page={per}" if number > 1 else None,
                "$itemsPerPage": per, "$items": items[(number - 1) * per:number * per]}

    def api(self, request):
        name = request.url.path.removeprefix("/v3.1/")
        params = dict(request.url.params)
        self.calls.append((name, params, dict(request.headers)))
        assert request.headers["Authorization"].startswith("Bearer at-")
        if self.fail_next:
            return self.fail_next.pop(0)
        if name == "businesses":
            assert "x-business" not in request.headers
            return httpx.Response(200, json={**self.page(name, [ref("businesses", BUSINESS, "Brightwater Trading"),
                                                                ref("businesses", OTHER_BUSINESS, "Client Two")], params),
                                             "$items_per_page": 2147483647})
        assert request.headers["X-Business"] == BUSINESS
        served = {"X-Business": self.answer_for or BUSINESS}
        if name == f"businesses/{BUSINESS}":
            return httpx.Response(200, json={"id": BUSINESS, "displayed_as": "Brightwater Trading",
                                             "name": "Brightwater Trading Ltd", "country": {"id": "GB"}})
        if name in self.forbidden:
            return httpx.Response(403, headers=served, json=[{"$severity": "error", "$dataCode": "MultiUserAccessDenied",
                                                              "$message": "Access denied", "$source": ""}])
        lists = {
            "ledger_accounts": lambda: ACCOUNTS,
            "ledger_account_types": lambda: [ref("ledger_account_types", k) for k in ("BANK", "SALES", "OVERHEADS")],
            "contacts": lambda: [{"id": k, "displayed_as": v, "name": v, "reference": k.upper(), "is_active": True,
                                  "contact_types": [ref("contact_types", "CUSTOMER" if k.startswith("cust") else "VENDOR")]}
                                 for k, v in CONTACTS.items()],
            "products": lambda: [{"id": "p-1", "item_code": "WID", "description": "Widget", "active": True}],
            "ledger_entries": lambda: self.window(self.entries(), params),
            "transactions": lambda: self.window(self.transaction_records(), params),
            "sales_invoices": lambda: SALES_INVOICES,
            "purchase_invoices": lambda: PURCHASE_INVOICES,
            "bank_transfers": lambda: [{"id": "bt-1", "date": "2026-10-05", "amount": 250.0,
                                        "reference": "TRF-1"}],
        }
        if name in lists:
            return httpx.Response(200, headers=served, json=self.page(name, list(lists[name]()), params))
        if name == "financial_settings":
            return httpx.Response(200, headers=served, json=self.financial)
        if name == "trial_balance":
            if self.tb_status != 200:
                return httpx.Response(self.tb_status, headers=served, json=[{"$dataCode": "PathNotFound",
                                                                             "$message": "The requested path is not found."}])
            return httpx.Response(200, headers=served, json=self.trial_balance(params))
        return httpx.Response(404, json=[{"$severity": "error", "$dataCode": "PathNotFound",
                                          "$message": "The requested path is not found.", "$source": "Gateway"}])

    def __call__(self, request):
        if request.url.host == "oauth.accounting.sage.com":
            return self.oauth(request)
        assert request.url.host == "api.accounting.sage.com" and request.url.path.startswith("/v3.1/")
        return self.api(request)


@pytest.fixture
def fake():
    return FakeSage()


@pytest.fixture
def http(fake):
    return httpx.Client(transport=httpx.MockTransport(fake))


@pytest.fixture
def keychain():
    store = MemorySecretStore()
    save_app(store, "app-id", "app-secret")
    return store


@pytest.fixture
def auth(keychain, http, clock):
    return SageAuth.bring_your_own(keychain, http, clock)


@pytest.fixture
def login(auth):
    return auth.exchange_code("GB/12abc", REDIRECT, verifier="v" * 43, country="GB")


def make_client(auth, login, http, business=BUSINESS):
    return SageClient(business, login.auth_id, auth, http, limiter=RateLimiter(per_minute=100_000, per_second=100_000),
                      sleep=lambda s: None)


@pytest.fixture
def client(auth, login, http):
    return make_client(auth, login, http)


@pytest.fixture
def connector(client):
    return SageConnector(client)


@pytest.fixture
def store(tmp_path):
    return SnapshotStore(tmp_path / "storage")


def cell(store, report, label, column):
    rows = store.sql(TENANT, "SELECT value_amount FROM report_cells WHERE report_name = ? AND row_label = ? "
                             "AND column_title = ?", [report, label, column]).to_pylist()
    assert len(rows) == 1, (report, label, column, rows)
    return rows[0]["value_amount"]


def trial_balance(store):
    return {r["account_id"]: r["debit"] - r["credit"]
            for r in store.sql(TENANT, "SELECT * FROM trial_balance").to_pylist()}


# -- login ------------------------------------------------------------------------------------


def test_authorize_url_asks_read_only_access_on_api_v31():
    url = authorize_url("app-id", REDIRECT, "state-1", code_challenge="c" * 43, country="GB")
    assert url.startswith("https://www.sageone.com/oauth2/auth/central?")
    query = parse_qs(url.split("?", 1)[1])
    assert query["filter"] == ["apiv3.1"] and query["scope"] == ["readonly"]
    assert query["response_type"] == ["code"] and query["state"] == ["state-1"]
    assert query["code_challenge_method"] == ["S256"] and query["country"] == ["gb"]


def test_app_secret_lives_in_the_keychain(keychain, http):
    assert load_app(keychain) == ("app-id", "app-secret")
    assert "app-secret" in keychain.get(APP_ENTRY)
    with pytest.raises(SageAuthError, match="no Sage app"):
        SageAuth.bring_your_own(MemorySecretStore(), http)
    with pytest.raises(ValueError):
        save_app(keychain, "app-id", "")


def test_code_exchange_stores_the_login_per_sage_user(fake, auth, login, keychain):
    form = fake.token_posts[0]
    assert form == {"grant_type": "authorization_code", "code": "GB/12abc", "redirect_uri": REDIRECT,
                    "code_verifier": "v" * 43, "client_id": "app-id", "client_secret": "app-secret"}
    assert login.auth_id == "c3c32d1c-41ba-483f-a3ff-49fdb57b9c38"  # requested_by_id
    assert login.country == "gb" and login.mode == "byo"
    stored = json.loads(keychain.get(f"sage:{login.auth_id}:login"))
    assert stored["refresh_token"] == "rt-1" and "at-1" not in json.dumps(stored)
    assert auth.access_token(login.auth_id) == "at-1"  # cached, no refresh


def test_refresh_rotates_and_stores_the_new_token_first(fake, auth, login, clock):
    clock.now += 250  # inside the last minute of a five-minute token
    assert auth.access_token(login.auth_id) == "at-2"
    assert fake.token_posts[-1]["grant_type"] == "refresh_token" and fake.token_posts[-1]["refresh_token"] == "rt-1"
    assert auth.login(login.auth_id).refresh_token == "rt-2"
    clock.now += 250
    assert auth.access_token(login.auth_id) == "at-3"
    assert fake.token_posts[-1]["refresh_token"] == "rt-2"  # the rotated one, not the spent rt-1
    assert auth.login(login.auth_id).refresh_token == "rt-3"


def test_refresh_recovers_when_another_process_rotated_the_token(fake, keychain, http, clock):
    class StaleOnce(MemorySecretStore):
        stale = None

        def get(self, name):
            if self.stale is not None:
                value, self.stale = self.stale, None
                return value
            return super().get(name)

    store = StaleOnce()
    save_app(store, "app-id", "app-secret")
    first = SageAuth.bring_your_own(store, http, clock)
    login = first.exchange_code("code", REDIRECT)
    old = store.get(f"sage:{login.auth_id}:login")
    clock.now += 400
    assert first.access_token(login.auth_id) == "at-2"  # spends rt-1, stores rt-2
    second = SageAuth.bring_your_own(store, http, clock)
    store.stale = old  # the second process read the login before the first one rotated it
    assert second.access_token(login.auth_id) == "at-3"
    assert [f.get("refresh_token") for f in fake.token_posts[1:]] == ["rt-1", "rt-1", "rt-2"]
    assert store.get(f"sage:{login.auth_id}:login") and second.login(login.auth_id).refresh_token == "rt-3"


def test_login_expires_after_31_days_unused(auth, login, clock):
    clock.now += 31 * 24 * 3600 + 1
    with pytest.raises(SageAuthError, match="31 days"):
        auth.access_token(login.auth_id)


def test_token_errors_name_the_error_never_the_token(auth, fake):
    with pytest.raises(SageAuthError, match="invalid_grant") as caught:
        auth.exchange_code("expired", REDIRECT)
    assert caught.value.error == "invalid_grant" and "at-" not in str(caught.value)


def test_revoke_sends_the_refresh_token_and_forgets_the_login(fake, auth, login, keychain):
    auth.revoke(login.auth_id)
    assert fake.revoked == [{"client_id": "app-id", "client_secret": "app-secret", "token": "rt-1"}]
    assert auth.login(login.auth_id) is None


# -- businesses and the client ----------------------------------------------------------------------


def test_businesses_are_listed_without_x_business_and_one_is_chosen(fake, auth, login, http):
    found = businesses(auth, login.auth_id, http, limiter=RateLimiter(per_minute=1000, per_second=1000))
    assert [b["id"] for b in found] == [BUSINESS, OTHER_BUSINESS]
    path, params, headers = fake.calls[-1]
    assert path == "businesses" and params["active_only"] == "true" and "x-business" not in headers
    with pytest.raises(ValueError, match="2 businesses"):
        choose_business(found)
    assert choose_business(found, BUSINESS)["displayed_as"] == "Brightwater Trading"
    assert choose_business(found[:1])["id"] == BUSINESS
    with pytest.raises(ValueError, match="cannot see"):
        choose_business(found, "someone-elses")


def test_client_names_the_business_and_refuses_answers_for_another(fake, client):
    assert client.get("financial_settings")["base_currency"]["id"] == "GBP"
    assert fake.calls[-1][2]["x-business"] == BUSINESS
    fake.answer_for = OTHER_BUSINESS  # e.g. Sage fell back to the lead business
    with pytest.raises(SageWrongBusiness):
        client.get("financial_settings")


def test_client_pages_until_next_is_null(fake, client):
    assert [a["id"] for a in client.all("ledger_accounts")] == [a["id"] for a in ACCOUNTS]
    pages = [(p["page"], p["items_per_page"]) for name, p, _ in fake.calls if name == "ledger_accounts"]
    assert pages == [("1", "200"), ("2", "200"), ("3", "200")]  # a fourth page would repeat the third


def test_client_refreshes_once_on_401(fake, client):
    fake.fail_next = [httpx.Response(401, json=[{"$dataCode": "AccessTokenExpiredError",
                                                 "$message": "Your Access token has expired."}])]
    posts = len(fake.token_posts)
    assert client.get("financial_settings")["year_end_date"] == "2027-03-31"
    assert len(fake.token_posts) == posts + 1
    fake.fail_next = [httpx.Response(401, json=[{"$dataCode": "AccessTokenExpiredError", "$message": "expired"}])] * 2
    with pytest.raises(SageAuthError, match="connect again"):
        client.get("financial_settings")


def test_client_backs_off_on_429_and_5xx(fake, client):
    waits = []
    client.sleep = waits.append
    fake.fail_next = [httpx.Response(429), httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(503)]
    assert client.get("financial_settings")["accounting_type"] == "accrual"
    assert waits == [5.0, 7.0, 8.0]
    fake.fail_next = [httpx.Response(429)] * client.max_attempts
    with pytest.raises(SageRateLimited):
        client.get("financial_settings")


def test_403_means_the_role_does_not_reach_the_area(client):
    with pytest.raises(SageNotPermitted, match="MultiUserAccessDenied"):
        client.get("services")


# -- classification and dates -----------------------------------------------------------------------


def test_classification_follows_group_then_type_then_words():
    # The journals guide's example: group ASSET, type FIXED_ASSETS.
    assert classification({"ledger_account_group": {"id": "ASSET", "displayed_as": "Asset"},
                           "ledger_account_type": {"id": "FIXED_ASSETS"}}) == "Asset"
    assert classification({"ledger_account_type": {"id": "SALES"}}) == "Revenue"
    assert classification({"ledger_account_type": {"id": "DIRECT_EXPENSES"}}) == "Expense"
    assert classification({"ledger_account_type": {"id": "LINE_OF_CREDIT"}}) == "Liability"
    assert classification({"ledger_account_type": {"id": "EQUITY"}}) == "Equity"
    # A group that names a class wins over the type (a credit card kept as a bank account).
    assert classification({"ledger_account_group": {"id": "LIABILITY"}, "ledger_account_type": {"id": "BANK"}}) == "Liability"
    assert classification({"ledger_account_type": {"id": "COST_OF_SALES"}}) == "Expense"
    assert classification({"ledger_account_type": {"id": "X", "displayed_as": "Other current assets"}}) == "Asset"
    assert classification({"ledger_account_type": {"id": "MYSTERY"}}) is None
    info = account_info(ACCOUNTS[5])
    assert info["pnl_section"] == "Cost of Goods Sold" and info["bs_section"] is None and info["code"] == "5000"
    long_term = account_info({"id": "x", "ledger_account_type": {"id": "FUTURE_LIABILITY"}})
    assert long_term["bs_section"] == ("Liabilities and Equity", "Liabilities", "Long-Term Liabilities")
    card = account_info({"id": "c", "ledger_account_group": {"id": "LIABILITY"}, "ledger_account_type": {"id": "BANK"}})
    assert card["bs_section"] == ("Liabilities and Equity", "Liabilities", "Current Liabilities")


def test_fiscal_years_run_between_anniversaries_of_the_year_end():
    assert fiscal_year_start(date(2026, 10, 31), date(2027, 3, 31)) == date(2026, 4, 1)
    assert fiscal_year_start(date(2026, 3, 31), date(2027, 3, 31)) == date(2025, 4, 1)
    # Mid-month year ends, as in the reference's example (15 Dec) and UK sole traders (5 Apr).
    assert fiscal_year_start(date(2026, 12, 15), date(2024, 12, 15)) == date(2025, 12, 16)
    assert fiscal_year_start(date(2026, 12, 16), date(2024, 12, 15)) == date(2026, 12, 16)
    assert fiscal_year_start(date(2026, 4, 6), date(2025, 4, 5)) == date(2026, 4, 6)
    assert fiscal_year_start(date(2025, 3, 1), date(2024, 2, 29)) == date(2025, 3, 1)


def test_month_runs():
    assert month_runs(["2026-10", "2026-09", "2024-03", "2026-12"]) == [
        (date(2024, 3, 1), date(2024, 3, 31)), (date(2026, 9, 1), date(2026, 10, 31)),
        (date(2026, 12, 1), date(2026, 12, 31))]


# -- the connector ----------------------------------------------------------------------------------


def test_meets_the_connector_interface(connector):
    assert isinstance(connector, Connector)
    assert connector.provider == "sage" and connector.account_id == BUSINESS and connector.tenant_id == TENANT


def test_company_settings(connector, fake):
    settings = connector.company_settings()
    assert settings.name == "Brightwater Trading Ltd" and settings.home_currency == "GBP"
    assert settings.multicurrency is True and settings.fiscal_year_start_month == 4
    assert connector.basis() == "Accrual"
    fake.financial["accounting_type"] = "cash"
    assert SageConnector(connector.client).basis() == "Cash"


def test_ledger_signs_and_what_is_left_out(connector, store):
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert "Accrual.2025-05" in result["general_ledger"]  # full history, before the window
    assert "Accrual.2026-11" not in result["general_ledger"]
    lines = store.sql(TENANT, "SELECT * FROM general_ledger").to_pylist()
    assert len(lines) == 18  # no deleted entry, no entry of a deleted transaction, nothing after the end
    assert not {r["transaction_id"] for r in lines} & {"t-dead", "t-late"}
    assert sum(r["debit"] for r in lines) == sum(r["credit"] for r in lines) == Decimal(17100)
    assert all(r["debit"] >= 0 and r["credit"] >= 0 and r["amount"] == r["debit"] - r["credit"] for r in lines)
    credit_note = {r["account_id"]: r for r in lines if r["transaction_id"] == "t-cn1"}
    assert credit_note["la-debtors"]["credit"] == 100 and credit_note["la-debtors"]["debit"] == 0
    assert credit_note["la-sales"]["debit"] == 100
    invoice = [r for r in lines if r["line_item_id"] == "t-inv1-1"][0]
    assert invoice["transaction_type"] == "SALES_INVOICE" and invoice["doc_number"] == "SI-1"
    assert invoice["account_classification"] == "Revenue" and invoice["account_code"] == "4000"
    assert invoice["contact_type"] == "Customer" and invoice["contact_name"] == "Acme Ltd"
    assert invoice["currency"] == "GBP" and invoice["source_ref"] == "sage:ledger_entries/t-inv1-1"
    assert any("budgets" in n for n in result["notes"])
    assert any("services" in n for n in result["notes"])  # 403 on services: skipped, not fatal
    documents = {r["document_id"]: r for r in store.sql(TENANT, "SELECT * FROM documents").to_pylist()}
    assert len(documents) == 8  # 5 sales invoices, 2 purchase invoices and a bank transfer
    assert (documents["Invoice:si-1"]["status"], documents["Invoice:si-1"]["amount_due"],
            documents["Invoice:si-1"]["contact_name"]) == ("Unpaid", Decimal("2400.0000"), "Acme Ltd")
    assert documents["Bill:pi-1"]["document_number"] == "PI-1"
    assert (documents["Transfer:bt-1"]["document_number"], documents["Transfer:bt-1"]["total"]) == \
        ("TRF-1", Decimal("250.0000"))


def test_ledger_entry_without_a_transaction_fails_loudly():
    with pytest.raises(ValueError, match="attributes"):
        ledger_rows([{"id": "e1", "date": "2026-10-01", "debit": "1.0", "credit": "0.0",
                      "ledger_account": {"id": "la-bank"}}], {}, {}, TENANT, "X", "GBP")


def test_master_data(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    rows = store.sql(TENANT, "SELECT entity_type, count(*) AS n FROM master_data GROUP BY 1 ORDER BY 1").to_pylist()
    assert {r["entity_type"]: r["n"] for r in rows} == {"Account": 7, "Business": 1, "Contact": 3,
                                                        "LedgerAccountType": 3, "Product": 1}
    business = store.sql(TENANT, "SELECT record_json FROM master_data WHERE entity_type = 'Business'").to_pylist()
    assert json.loads(business[0]["record_json"])["financial_settings"]["year_end_date"] == "2027-03-31"


def test_trial_balance_balances_with_earlier_years_in_retained_earnings(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert trial_balance(store) == {"la-bank": 10400, "la-debtors": 2900, "la-creditors": -800, "la-capital": -10000,
                                    "la-sales": -2900, "la-cos": 800, "la-rent": 500, "retained-earnings": -900}
    rows = store.sql(TENANT, "SELECT * FROM trial_balance").to_pylist()
    assert sum(r["debit"] for r in rows) == sum(r["credit"] for r in rows) == Decimal(14600)
    rent = [r for r in rows if r["account_id"] == "la-rent"][0]
    assert rent["classification"] == "Expense" and rent["account_type"] == "OVERHEADS"


def test_profit_and_loss_by_month(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "ProfitAndLoss", "Sales Type A", "Apr 2026") == 2400
    assert cell(store, "ProfitAndLoss", "Sales Type A", "Oct 2026") == 500  # 600 invoiced, 100 credited
    assert cell(store, "ProfitAndLoss", "Cost of sales - goods", "May 2026") == 800
    assert cell(store, "ProfitAndLoss", "Gross Profit", "Total") == 2100
    assert cell(store, "ProfitAndLoss", "Net Income", "Total") == 1600
    assert cell(store, "ProfitAndLoss", "Net Income", "Sep 2026") == -500


def test_balance_sheet_by_month_balances(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "BalanceSheet", "Total Assets", "Oct 2026") == 13300
    assert cell(store, "BalanceSheet", "Total Liabilities", "Oct 2026") == 800
    assert cell(store, "BalanceSheet", "Retained Earnings", "Oct 2026") == 900
    assert cell(store, "BalanceSheet", "Net Income", "Oct 2026") == 1600
    for month in ("Apr 2026", "May 2026", "Sep 2026", "Oct 2026"):
        assert cell(store, "BalanceSheet", "Total Assets", month) == \
            cell(store, "BalanceSheet", "Total Liabilities and Equity", month)


def test_aging_from_open_invoices(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "AgedReceivables", "Acme Ltd", "Current") == 600
    assert cell(store, "AgedReceivables", "Acme Ltd", "91 and over") == 2400
    assert cell(store, "AgedReceivables", "Globex Inc", "31 - 60") == 400  # dollars, in pounds
    assert cell(store, "AgedReceivables", "TOTAL", "Total") == 3400  # paid, draft and void left out
    assert cell(store, "AgedPayables", "Supplier Co", "91 and over") == 800
    assert cell(store, "AgedPayables", "Supplier Co", "1 - 30") == 50  # disputed is still owed
    nums = store.sql(TENANT, "SELECT value_text FROM report_cells WHERE report_name = 'AgedPayableDetail' "
                             "AND column_title = 'Num' AND row_kind = 'data' ORDER BY row_index").to_pylist()
    assert [n["value_text"] for n in nums] == ["SUP-80", "SUP-77"]
    assert cell(store, "AgedReceivableDetail", "TOTAL", "Open Balance") == 3400


def test_sage_trial_balance_is_stored_and_ties_out(fake, connector, store):
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert "SageTrialBalance" in result["reports"]
    assert not any("disagrees" in n for n in result["notes"])
    assert cell(store, "SageTrialBalance", "Rent (7100)", "Debit") == 500
    fake.tb_skew = {"la-rent": 10}
    connector.pull_reports(store, date(2026, 4, 1), AS_OF, today=AS_OF)
    note = [n for n in connector.notes if "disagrees" in n][0]
    assert "Rent (7100): Sage moved 510.00, the ledger 500.00" in note


def test_without_sages_trial_balance_the_rest_still_builds(fake, connector, store):
    fake.tb_status = 404  # the US, Spain and France: not documented there
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert "SageTrialBalance" not in result["reports"] and "BalanceSheet" in result["reports"]
    assert any("did not answer" in n for n in result["notes"])


def test_changed_months_include_the_old_month_of_a_moved_transaction(fake, connector, store):
    with pytest.raises(FullSyncRequired):
        connector.changed_months(store, datetime(2026, 11, 1, tzinfo=timezone.utc), datetime.now(timezone.utc))
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    new = "2026-11-05T10:00:00Z"
    rent = [t for t in fake.transactions if t["id"] == "t-rent1"][0]
    rent.update(date="2026-10-01", updated_at=new)  # moved from September to October
    fake.transactions.append({"id": "t-new", "date": "2026-10-25", "type": "OTHER_RECEIPT", "reference": "OR-1",
                              "contact": None, "lines": [("la-bank", "50.0", "0.0"), ("la-sales", "0.0", "50.0")],
                              "deleted": False, "updated_at": new})
    fake.calls.clear()
    months = connector.changed_months(store, datetime(2026, 11, 1, tzinfo=timezone.utc), datetime.now(timezone.utc))
    assert months == {"2026-09", "2026-10"}
    asked = {name: p for name, p, _ in fake.calls}
    assert asked["transactions"]["updated_or_created_since"] == "2026-10-31T23:55:00+00:00"
    assert asked["ledger_entries"]["updated_or_created_since"] == "2026-10-31T23:55:00+00:00"

    fake.calls.clear()
    result = connector.pull_recent(store, months, date(2026, 4, 1), AS_OF, AS_OF)
    assert set(result["general_ledger"]) == {"Accrual.2026-09", "Accrual.2026-10"}
    ledger_calls = [p for name, p, _ in fake.calls if name == "ledger_entries"]
    assert {(p["from_date"], p["to_date"]) for p in ledger_calls} == {("2026-09-01", "2026-10-31")}
    assert cell(store, "ProfitAndLoss", "Rent", "Sep 2026") is None
    assert cell(store, "ProfitAndLoss", "Rent", "Oct 2026") == 500
    assert trial_balance(store)["la-bank"] == 10450
    assert cell(store, "BalanceSheet", "Total Assets", "Oct 2026") == \
        cell(store, "BalanceSheet", "Total Liabilities and Equity", "Oct 2026")


def test_a_deleted_transaction_leaves_its_month(fake, connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    invoice = [t for t in fake.transactions if t["id"] == "t-inv2"][0]
    invoice.update(deleted=True, updated_at="2026-11-05T10:00:00Z")
    months = connector.changed_months(store, datetime(2026, 11, 1, tzinfo=timezone.utc), datetime.now(timezone.utc))
    assert months == {"2026-10"}
    connector.pull_recent(store, months, date(2026, 4, 1), AS_OF, AS_OF)
    assert trial_balance(store)["la-debtors"] == 2300
    assert not store.sql(TENANT, "SELECT * FROM general_ledger WHERE transaction_id = 't-inv2'").num_rows


def test_the_other_basis_is_refused(connector, store):
    with pytest.raises(ValueError, match="accrual basis"):
        connector.pull_general_ledger(store, date(2026, 4, 1), AS_OF, basis="Cash")
