"""Zoho Books connector against a fake Zoho that answers in the shapes Zoho's
API reference documents (zoho.com/books/api/v3, checked 10 Nov 2026)."""

from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest

from yoraito_core.connectors.base import Connector
from yoraito_core.connectors.zoho.auth import ZohoAuth, ZohoAuthError, api_domain, authorize_url
from yoraito_core.connectors.zoho.client import ZohoClient, ZohoDailyLimit, ZohoError
from yoraito_core.connectors.zoho.connector import ZohoConnector, fiscal_start_month
from yoraito_core.connectors.zoho.reports import classification
from yoraito_core.ratelimit import RateLimiter
from yoraito_core.secretstore import MemorySecretStore
from yoraito_core.storage import SnapshotStore

ORG = "60001234"
TENANT = f"zoho-{ORG}"
AS_OF = date(2026, 10, 31)

ACCOUNTS = [
    {"account_id": "bank", "account_name": "Business Bank", "account_code": "1000", "account_type": "bank", "is_active": True},
    {"account_id": "ar", "account_name": "Accounts Receivable", "account_code": "1200", "account_type": "accounts_receivable", "is_active": True},
    {"account_id": "ap", "account_name": "Accounts Payable", "account_code": "2000", "account_type": "accounts_payable", "is_active": True},
    {"account_id": "equity", "account_name": "Owner's Equity", "account_code": "3000", "account_type": "equity", "is_active": True},
    {"account_id": "sales", "account_name": "Sales", "account_code": "4000", "account_type": "income", "is_active": True},
    {"account_id": "cogs", "account_name": "Cost of Goods Sold", "account_code": "5000", "account_type": "cost_of_goods_sold", "is_active": True},
    {"account_id": "rent", "account_name": "Rent Expense", "account_code": "6000", "account_type": "expense", "is_active": True},
]

# (date, transaction id, type, number, [(account, debit, credit)])
TRANSACTIONS = [
    ("2025-06-10", "inv1", "invoice", "INV-1", [("ar", 1000, 0), ("sales", 0, 1000)]),
    ("2025-07-01", "pay1", "customer_payment", "PAY-1", [("bank", 1000, 0), ("ar", 0, 1000)]),
    ("2026-01-15", "jnl1", "journal", "JE-1", [("bank", 3000, 0), ("equity", 0, 3000)]),
    ("2026-03-20", "exp1", "expense", "EXP-1", [("rent", 200, 0), ("bank", 0, 200)]),
    ("2026-09-05", "inv2", "invoice", "INV-2", [("ar", 5000, 0), ("sales", 0, 5000)]),
    ("2026-10-02", "bill1", "bill", "BILL-1", [("cogs", 2000, 0), ("ap", 0, 2000)]),
    ("2026-10-20", "exp2", "expense", "EXP-2", [("rent", 500, 0), ("bank", 0, 500)]),
    ("2026-11-03", "inv3", "invoice", "INV-3", [("ar", 700, 0), ("sales", 0, 700)]),  # after AS_OF
]


def account_transactions(account_id):
    out = []
    for day, tid, kind, number, lines in TRANSACTIONS:
        for acc, debit, credit in lines:
            if acc == account_id:
                out.append({"categorized_transaction_id": f"{tid}-{acc}", "transaction_id": tid,
                            "transaction_type": kind, "transaction_status": "posted", "transaction_date": day,
                            "account_id": acc, "customer_id": "cust1" if kind == "invoice" else "",
                            "payee": "Acme" if kind == "invoice" else "", "description": number,
                            "entry_number": number, "reference_number": "", "currency_code": "INR",
                            "debit_or_credit": "debit" if debit else "credit",
                            "debit_amount": debit or "", "credit_amount": credit or "",
                            "offset_account_name": "", "reconcile_status": ""})
    return out


class FakeZoho:
    """Routes Zoho Books API and accounts calls; records what was asked."""

    def __init__(self):
        self.calls = []
        self.token_posts = []
        self.fail_next = []  # responses to return before the normal answer
        self.token_body = {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600,
                           "api_domain": "https://www.zohoapis.in", "token_type": "Bearer"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.path.startswith("/oauth/v2/token"):
            form = parse_qs(request.content.decode())
            self.token_posts.append((url.host, url.path, {k: v[0] for k, v in form.items()}))
            return httpx.Response(200, json=self.token_body)
        path = url.path.removeprefix("/books/v3/")
        params = dict(url.params)
        self.calls.append((path, params))
        if self.fail_next:
            return self.fail_next.pop(0)
        assert params.get("organization_id") == ORG
        assert request.headers["Authorization"].startswith("Zoho-oauthtoken ")
        ok = {"code": 0, "message": "success"}
        if path == f"organizations/{ORG}":
            return httpx.Response(200, json={**ok, "organization": {
                "organization_id": ORG, "name": "Kumar Traders", "currency_code": "INR",
                "fiscal_year_start_month": 3}})
        if path == "settings/currencies":
            return httpx.Response(200, json={**ok, "currencies": [{"currency_code": "INR"}, {"currency_code": "USD"}]})
        if path == "chartofaccounts":
            page = int(params.get("page", 1))  # two pages, to exercise paging
            chunk = ACCOUNTS[:4] if page == 1 else ACCOUNTS[4:]
            return httpx.Response(200, json={**ok, "chartofaccounts": chunk,
                                             "page_context": {"page": page, "has_more_page": page == 1}})
        if path == "chartofaccounts/accounttransactions":
            rows = account_transactions(params["account_id"])
            rows = [r for r in rows if r["transaction_date"] <= params["date_end"]
                    and r["transaction_date"] >= params.get("date_start", "0000")]
            return httpx.Response(200, json={**ok, "transactions": rows, "page_context": {"has_more_page": False}})
        if path == "contacts":
            return httpx.Response(200, json={**ok, "contacts": [
                {"contact_id": "cust1", "contact_name": "Acme", "contact_type": "customer", "status": "active"}],
                "page_context": {"has_more_page": False}})
        if path == "items":
            return httpx.Response(200, json={**ok, "items": [{"item_id": "i1", "name": "Widget", "sku": "W1",
                                                              "status": "active"}]})
        if path == "invoices":
            inv2 = {"invoice_id": "inv2", "invoice_number": "INV-2", "customer_id": "cust1", "customer_name": "Acme",
                    "status": params.get("status", "overdue"), "date": "2026-09-05", "due_date": "2026-10-05", "total": 5000,
                    "balance": 5000, "currency_code": "INR", "exchange_rate": 1}
            # INV-2 is both overdue and unpaid: listed twice, counted once.
            status = params.get("status")
            return httpx.Response(200, json={**ok, "invoices": [inv2] if status in (None, "overdue", "unpaid") else []})
        if path == "bills":
            bill = {"bill_id": "bill1", "bill_number": "BILL-1", "vendor_id": "v1", "vendor_name": "Supplier Co",
                    "status": "overdue", "date": "2026-10-02", "due_date": "2026-10-17", "total": 2000,
                    "balance": 2000, "currency_code": "INR", "exchange_rate": 1}
            return httpx.Response(200, json={**ok, "bills": [bill] if params.get("status") in (None, "overdue") else []})
        return httpx.Response(404, json={"code": 5, "message": "Invalid URL Passed"})


@pytest.fixture
def fake():
    return FakeZoho()


@pytest.fixture
def auth(fake):
    auth = ZohoAuth("client-id", "client-secret", MemorySecretStore(), httpx.Client(transport=httpx.MockTransport(fake)))
    return auth


@pytest.fixture
def login(auth):
    return auth.exchange_code("code-1", "http://localhost:8765/oauth/zoho/callback", "https://accounts.zoho.in")


@pytest.fixture
def client(fake, auth, login):
    return ZohoClient(ORG, login.auth_id, auth, httpx.Client(transport=httpx.MockTransport(fake)), login.api_domain,
                      limiter=RateLimiter(per_minute=10_000, per_second=10_000), sleep=lambda s: None)


@pytest.fixture
def connector(client):
    return ZohoConnector(client)


@pytest.fixture
def store(tmp_path):
    return SnapshotStore(tmp_path / "storage")


def table(store, dataset, sql):
    return store.sql(TENANT, sql).to_pylist()


def cell(store, report, label, column):
    rows = store.sql(TENANT, "SELECT value_amount FROM report_cells WHERE report_name = ? AND row_label = ? "
                             "AND column_title = ?", [report, label, column]).to_pylist()
    assert len(rows) == 1, (report, label, column, rows)
    return rows[0]["value_amount"]


# -- login ------------------------------------------------------------------------------------


def test_authorize_url_asks_read_only_scopes():
    url = authorize_url("client-id", "http://localhost:8765/oauth/zoho/callback", "state-1")
    query = parse_qs(url.split("?", 1)[1])
    assert url.startswith("https://accounts.zoho.com/oauth/v2/auth?")
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    scopes = query["scope"][0].split(",")
    assert all(s.endswith(".READ") for s in scopes)
    assert "ZohoBooks.accountants.READ" in scopes
    assert {"ZohoBooks.creditnotes.READ", "ZohoBooks.debitnotes.READ", "ZohoBooks.customerpayments.READ",
            "ZohoBooks.vendorpayments.READ", "ZohoBooks.banking.READ", "ZohoBooks.expenses.READ",
            "ZohoBooks.estimates.READ", "ZohoBooks.projects.READ", "ZohoBooks.purchaseorders.READ",
            "ZohoBooks.salesorders.READ", "ZohoBooks.deliverychallans.READ"} <= set(scopes)


def test_code_goes_to_the_users_data_centre(fake, login, auth):
    host, path, form = fake.token_posts[0]
    assert (host, path) == ("accounts.zoho.in", "/oauth/v2/token")
    assert form["grant_type"] == "authorization_code" and form["client_secret"] == "client-secret"
    assert login.accounts_server == "https://accounts.zoho.in"
    assert login.api_domain == "https://www.zohoapis.in"
    assert auth.login(login.auth_id).refresh_token == "rt-1"


def test_unknown_accounts_server_is_refused_before_the_secret_is_sent(fake, auth):
    with pytest.raises(ZohoAuthError, match="accounts server"):
        auth.exchange_code("code-1", "http://localhost/cb", "https://accounts.zoho.evil.example")
    assert fake.token_posts == []


def test_api_domain_must_be_zoho():
    assert api_domain("https://www.zohoapis.eu") == "https://www.zohoapis.eu"
    with pytest.raises(ZohoAuthError):
        api_domain("https://www.zohoapis.eu.evil.example")


def test_token_error_in_a_200_body(fake, auth):
    fake.token_body = {"error": "invalid_code"}
    with pytest.raises(ZohoAuthError, match="invalid_code"):
        auth.exchange_code("bad", "http://localhost/cb", "https://accounts.zoho.eu")


def test_refresh_uses_the_stored_accounts_server_and_keeps_the_refresh_token(fake, auth, login):
    auth.invalidate_access(login.auth_id)
    fake.token_body = {"access_token": "at-2", "expires_in": 3600, "api_domain": "https://www.zohoapis.in"}
    assert auth.access_token(login.auth_id) == "at-2"
    host, _, form = fake.token_posts[-1]
    assert host == "accounts.zoho.in" and form["grant_type"] == "refresh_token" and form["refresh_token"] == "rt-1"
    assert auth.login(login.auth_id).refresh_token == "rt-1"


# -- client -----------------------------------------------------------------------------------


def test_client_refreshes_once_on_401(fake, client):
    fake.fail_next = [httpx.Response(401, json={"code": 57, "message": "You are not authorized"})]
    posts = len(fake.token_posts)
    assert client.get(f"organizations/{ORG}")["organization"]["name"] == "Kumar Traders"
    assert len(fake.token_posts) == posts + 1


def test_client_waits_on_429_and_stops_on_the_daily_limit(fake, client):
    waits = []
    client.sleep = waits.append
    fake.fail_next = [httpx.Response(429, headers={"Retry-After": "3"}, json={"code": 45, "message": "Too many requests"})]
    assert client.get("settings/currencies")["currencies"]
    assert waits == [3.0]
    fake.fail_next = [httpx.Response(429, json={"code": 45, "message": "You have exceeded the maximum number of API "
                                                                          "requests per day"})]
    with pytest.raises(ZohoDailyLimit):
        client.get("settings/currencies")


def test_client_raises_on_a_nonzero_code(fake, client):
    fake.fail_next = [httpx.Response(200, json={"code": 1002, "message": "Organization does not exist"})]
    with pytest.raises(ZohoError, match="1002"):
        client.get(f"organizations/{ORG}")


def test_client_pages_until_has_more_page_is_false(client):
    assert [a["account_id"] for a in client.all("chartofaccounts", "chartofaccounts")] == [a["account_id"] for a in ACCOUNTS]


# -- connector --------------------------------------------------------------------------------


def test_meets_the_connector_interface(connector):
    assert isinstance(connector, Connector)
    assert connector.provider == "zoho" and connector.account_id == ORG and connector.tenant_id == TENANT


def test_company_settings(connector):
    settings = connector.company_settings()
    assert settings.name == "Kumar Traders" and settings.home_currency == "INR"
    assert settings.fiscal_year_start_month == 4  # Zoho's 3 is 0-based: April
    assert settings.multicurrency is True


def test_fiscal_start_month_parsing():
    assert fiscal_start_month(0) == 1 and fiscal_start_month(3) == 4 and fiscal_start_month(11) == 12
    assert fiscal_start_month("april") == 4 and fiscal_start_month(None) == 1


def test_classification_covers_zoho_types():
    assert classification("bank") == "Asset" and classification("accounts_payable") == "Liability"
    assert classification("cost_of_goods_sold") == "Expense" and classification("other_income") == "Revenue"
    assert classification("some_new_asset_type") == "Asset"


def test_pull_all_builds_the_ledger_from_every_account(connector, store):
    result = connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert "Accrual.2025-06" in result["general_ledger"]  # full history, before the window
    assert "Accrual.2026-11" not in result["general_ledger"]  # nothing after the end date
    lines = table(store, "general_ledger", "SELECT * FROM general_ledger ORDER BY transaction_date, account_id")
    assert len(lines) == 14
    assert sum(r["debit"] for r in lines) == sum(r["credit"] for r in lines) == Decimal(12700)
    bill = [r for r in lines if r["transaction_id"] == "bill1" and r["account_id"] == "cogs"][0]
    assert bill["account_classification"] == "Expense" and bill["currency"] == "INR"
    assert bill["debit"] == Decimal(2000) and bill["doc_number"] == "BILL-1"
    assert any("budgets" in n for n in result["notes"])
    documents = {r["document_id"]: r for r in table(store, "documents", "SELECT * FROM documents")}
    assert set(documents) == {"Invoice:inv2", "Bill:bill1"}
    assert (documents["Invoice:inv2"]["document_number"], documents["Invoice:inv2"]["status"],
            documents["Invoice:inv2"]["amount_due"]) == ("INV-2", "Overdue", Decimal(5000))
    assert documents["Bill:bill1"]["contact_name"] == "Supplier Co"


def test_trial_balance_balances_with_earlier_years_in_retained_earnings(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    rows = {r["account_id"]: r for r in table(store, "trial_balance", "SELECT * FROM trial_balance")}
    net = {a: r["debit"] - r["credit"] for a, r in rows.items()}
    assert net == {"bank": 3300, "ar": 5000, "ap": -2000, "equity": -3000, "sales": -5000, "cogs": 2000,
                   "rent": 500, "retained-earnings": -800}
    assert sum(r["debit"] for r in rows.values()) == sum(r["credit"] for r in rows.values()) == Decimal(10800)
    assert rows["sales"]["classification"] == "Revenue" and rows["sales"]["currency"] == "INR"


def test_profit_and_loss_by_month(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "ProfitAndLoss", "Sales", "Sep 2026") == 5000
    assert cell(store, "ProfitAndLoss", "Cost of Goods Sold", "Oct 2026") == 2000
    assert cell(store, "ProfitAndLoss", "Gross Profit", "Total") == 3000
    assert cell(store, "ProfitAndLoss", "Net Income", "Total") == 2500
    assert cell(store, "ProfitAndLoss", "Net Income", "Oct 2026") == -2500
    starts = store.sql(TENANT, "SELECT DISTINCT column_title, column_start, column_end FROM report_cells "
                               "WHERE report_name = 'ProfitAndLoss' AND column_title = 'Oct 2026'").to_pylist()
    assert starts == [{"column_title": "Oct 2026", "column_start": date(2026, 10, 1), "column_end": date(2026, 10, 31)}]


def test_balance_sheet_by_month_balances(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "BalanceSheet", "Total Assets", "Oct 2026") == 8300
    assert cell(store, "BalanceSheet", "Total Liabilities", "Oct 2026") == 2000
    assert cell(store, "BalanceSheet", "Retained Earnings", "Oct 2026") == 800
    assert cell(store, "BalanceSheet", "Net Income", "Oct 2026") == 2500
    for month in ("Apr 2026", "Sep 2026", "Oct 2026"):
        assert cell(store, "BalanceSheet", "Total Assets", month) == \
            cell(store, "BalanceSheet", "Total Liabilities and Equity", month)


def test_aging_from_open_invoices_and_bills(connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    assert cell(store, "AgedReceivables", "Acme", "1 - 30") == 5000  # 26 days past due, listed twice
    assert cell(store, "AgedReceivables", "TOTAL", "Total") == 5000
    assert cell(store, "AgedPayables", "Supplier Co", "1 - 30") == 2000
    assert cell(store, "AgedReceivableDetail", "Acme", "Open Balance") == 5000
    num = store.sql(TENANT, "SELECT value_text FROM report_cells WHERE report_name = 'AgedReceivableDetail' "
                            "AND row_label = 'Acme' AND column_title = 'Num'").to_pylist()
    assert num == [{"value_text": "INV-2"}]


def test_pull_recent_reads_only_the_recent_months(fake, connector, store):
    connector.pull_all(store, date(2026, 4, 1), AS_OF)
    fake.calls.clear()
    result = connector.pull_recent(store, ["2026-09", "2026-10"], date(2026, 4, 1), AS_OF, AS_OF)
    ledger_calls = [p for path, p in fake.calls if path == "chartofaccounts/accounttransactions"]
    assert len(ledger_calls) == len(ACCOUNTS)
    assert {(p["date_start"], p["date_end"]) for p in ledger_calls} == {("2026-09-01", "2026-10-31")}
    assert set(result["general_ledger"]) == {"Accrual.2026-09", "Accrual.2026-10"}
    assert cell(store, "BalanceSheet", "Total Assets", "Oct 2026") == 8300  # older months still stored


def test_changed_months_is_unknown(connector, store):
    assert connector.changed_months(store, datetime(2026, 10, 1, tzinfo=timezone.utc), datetime.now(timezone.utc)) is None


def test_cash_basis_is_refused(connector, store):
    with pytest.raises(ValueError, match="accrual"):
        connector.pull_general_ledger(store, date(2026, 4, 1), AS_OF, basis="Cash")


def test_document_amounts_are_converted_to_the_base_currency():
    from yoraito_core.connectors.zoho.documents import document_rows

    rows = document_rows([{"invoice_id": "fx-1", "invoice_number": "FX-1", "date": "2026-09-05",
                           "customer_id": "cust1", "customer_name": "Acme", "status": "unpaid",
                           "total": 100, "balance": 40, "exchange_rate": 83, "currency_code": "USD"}],
                         "Invoice", "Customer", "zoho-t")
    row = rows[0]
    assert (row["total"], row["amount_due"], row["amount_paid"]) == (Decimal(8300), Decimal(3320), Decimal(4980))


def test_estimates_and_recurring_documents_are_recognized():
    from yoraito_core.connectors.zoho.documents import document_rows

    estimate = document_rows([{"estimate_id": "est-1", "estimate_number": "EST-1", "date": "2026-09-01",
                               "expiry_date": "2026-10-01", "customer_id": "cust1", "customer_name": "Acme",
                               "status": "sent", "total": 500, "exchange_rate": 1}],
                             "Estimate", "Customer", "zoho-t")[0]
    assert (estimate["document_type"], estimate["document_number"], estimate["contact_type"]) == \
        ("Estimate", "EST-1", "Customer")
    assert estimate["due_date"] == date(2026, 10, 1)
    recurring = document_rows([{"recurring_invoice_id": "ri-1", "recurrence_name": "Monthly retainer",
                                "start_date": "2026-09-01", "customer_id": "cust1", "customer_name": "Acme",
                                "total": 1000, "exchange_rate": 1, "status": "active"}],
                              "Recurring Invoice", "Customer", "zoho-t")[0]
    assert (recurring["document_number"], recurring["document_type"]) == ("Monthly retainer", "Recurring Invoice")
    assert recurring["document_date"] == date(2026, 9, 1)
