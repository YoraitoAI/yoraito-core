"""Xero connector against a fake Xero in the shapes Xero's API reference shows."""

import base64
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from yoraito_core.connectors.base import Connector
from yoraito_core.connectors.xero.auth import XeroAuth, XeroAuthError, authorize_url, jwt_claims
from yoraito_core.connectors.xero.client import (
    XeroClient, XeroDailyLimit, XeroNotPermitted, parse_xero_date,
)
from yoraito_core.connectors.xero.connector import XeroConnector, pnl_requests, _months
from yoraito_core.connectors.xero.reports import (aging_cells, aging_detail_cells, journal_rows, report_cell_rows,
                                                   trial_balance_rows)
from yoraito_core.ledger import to_table
from yoraito_core.ratelimit import RateLimiter
from yoraito_core.secretstore import MemorySecretStore
from yoraito_core.storage import SnapshotStore

TENANT = "70784a63-d24b-46a9-a4db-0e70a274b056"
SALES, RENT, BANK, AR, AP = "acc-sales", "acc-rent", "acc-bank", "acc-ar", "acc-ap"
REGION = "tc-region"


def jwt(claims: dict) -> str:
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"h.{part}.s"


def ms(day: date) -> str:
    return f"/Date({int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)}+0000)/"


def cell(value, account=None):
    c = {"Value": value}
    if account:
        c["Attributes"] = [{"Value": account, "Id": "account"}]
    return c


def pnl_report(columns: list[tuple[str, dict[str, str]]]) -> dict:
    """columns: (title, {account: amount}); accounts sales and rent."""
    titles = [t for t, _ in columns]
    def row(label, account):
        return {"RowType": "Row", "Cells": [cell(label, account)] + [cell(v.get(account, "0.00"), account) for _, v in columns]}
    rows = [{"RowType": "Header", "Cells": [cell("")] + [cell(t) for t in titles]},
            {"RowType": "Section", "Title": "Income", "Rows": [row("Sales", SALES),
             {"RowType": "SummaryRow", "Cells": [cell("Total Income")] + [cell(v.get(SALES, "0.00")) for _, v in columns]}]}]
    if any(RENT in v for _, v in columns):
        rows.append({"RowType": "Section", "Title": "Less Operating Expenses", "Rows": [row("Rent", RENT),
                     {"RowType": "SummaryRow", "Cells": [cell("Total Operating Expenses")] + [cell(v.get(RENT, "0.00")) for _, v in columns]}]})
    rows.append({"RowType": "Section", "Rows": [{"RowType": "Row", "Cells": [cell("Net Profit")] + [
        cell(f"{Decimal(v.get(SALES, '0')) - Decimal(v.get(RENT, '0')):.2f}") for _, v in columns]}]})
    return {"ReportID": "ProfitAndLoss", "ReportName": "Profit and Loss", "Rows": rows}


TB = {"ReportID": "TrialBalance", "Rows": [
    {"RowType": "Header", "Cells": [cell("Account"), cell("Debit"), cell("Credit"), cell("YTD Debit"), cell("YTD Credit")]},
    {"RowType": "Section", "Title": "Revenue", "Rows": [
        {"RowType": "Row", "Cells": [cell("Sales (200)", SALES), cell("", SALES), cell("100.00", SALES), cell("", SALES), cell("1100.00", SALES)]}]},
    {"RowType": "Section", "Title": "Expenses", "Rows": [
        {"RowType": "Row", "Cells": [cell("Rent (400)", RENT), cell("50.00", RENT), cell("", RENT), cell("600.00", RENT), cell("", RENT)]}]},
    {"RowType": "Section", "Title": "Assets", "Rows": [
        {"RowType": "Row", "Cells": [cell("Checking (090)", BANK), cell("50.00", BANK), cell("", BANK), cell("500.00", BANK), cell("", BANK)]}]},
    {"RowType": "Section", "Rows": [{"RowType": "SummaryRow", "Cells": [cell("Total"), cell("100.00"), cell("100.00"), cell("1100.00"), cell("1100.00")]}]},
]}

ACCOUNTS = [
    {"AccountID": SALES, "Code": "200", "Name": "Sales", "Type": "REVENUE", "Class": "REVENUE", "Status": "ACTIVE"},
    {"AccountID": RENT, "Code": "400", "Name": "Rent", "Type": "EXPENSE", "Class": "EXPENSE", "Status": "ACTIVE"},
    {"AccountID": BANK, "Code": "090", "Name": "Checking", "Type": "BANK", "Class": "ASSET", "Status": "ACTIVE"},
    {"AccountID": AR, "Code": "610", "Name": "Accounts Receivable", "Type": "CURRENT", "Class": "ASSET", "Status": "ACTIVE"},
    {"AccountID": AP, "Code": "800", "Name": "Accounts Payable", "Type": "CURRLIAB", "Class": "LIABILITY", "Status": "ACTIVE"},
]


def journal(number, day, source_id, source_type, lines):
    return {"JournalID": f"j-{number}", "JournalNumber": number, "JournalDate": ms(day), "SourceID": source_id,
            "SourceType": source_type, "Reference": f"REF-{number}", "JournalLines": [
                {"JournalLineID": f"j-{number}-{i}", "AccountID": acc, "AccountCode": code, "AccountType": typ,
                 "AccountName": name, "NetAmount": amount, "TrackingCategories": tracking}
                for i, (acc, code, typ, name, amount, tracking) in enumerate(lines)]}


JOURNALS = [
    journal(1, date(2026, 9, 5), "inv-1", "ACCREC", [
        (AR, "610", "CURRENT", "Accounts Receivable", 1000.0, []),
        (SALES, "200", "REVENUE", "Sales", -1000.0, [{"TrackingCategoryID": REGION, "TrackingOptionID": "opt-north",
                                                    "Name": "Region", "Option": "North"}])]),
    journal(2, date(2026, 10, 1), "bill-1", "ACCPAY", [
        (RENT, "400", "EXPENSE", "Rent", 600.0, []), (AP, "800", "CURRLIAB", "Accounts Payable", -600.0, [])]),
]


class FakeXero:
    def __init__(self, journals_allowed=True):
        self.requests: list[httpx.Request] = []
        self.journals = list(JOURNALS)
        self.journals_allowed = journals_allowed
        self.refreshes = 0
        self.logins = 0
        # What GET /connections knows, each with the login (authEventId) that connected it.
        self.connections = [{"tenantId": TENANT, "tenantType": "ORGANISATION", "tenantName": "Maple", "authEventId": "event-1"},
                            {"tenantId": "pm", "tenantType": "PRACTICEMANAGER", "tenantName": None, "authEventId": "event-1"}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url, q = request.url, request.url.params
        if url.host == "identity.xero.com":
            form = parse_qs(request.content.decode())
            assert "client_secret" not in form
            self.refreshes += form["grant_type"] == ["refresh_token"]
            self.logins += form["grant_type"] == ["authorization_code"]
            claims = {"xero_userid": "user-1", "authentication_event_id": f"event-{self.logins}"}
            return httpx.Response(200, json={"access_token": jwt(claims), "expires_in": 1800,
                                             "refresh_token": f"rt-{self.refreshes}", "token_type": "Bearer"})
        if url.host == "api.xero.com" and url.path == "/connections":
            event = q.get("authEventId")
            return httpx.Response(200, json=[c for c in self.connections if not event or c["authEventId"] == event])
        assert request.headers["xero-tenant-id"] == TENANT
        name = url.path.split("/api.xro/2.0/")[1]
        page = int(q.get("page", 1))
        if name == "Organisation":
            return ok({"Organisations": [{"OrganisationID": "org-1", "Name": "Maple", "LegalName": "Maple Florist Ltd",
                                          "BaseCurrency": "NZD", "FinancialYearEndMonth": 3}]})
        if name == "Currencies":
            return ok({"Currencies": [{"Code": "NZD"}, {"Code": "USD"}]})
        if name == "TrackingCategories":
            return ok({"TrackingCategories": [{"TrackingCategoryID": REGION, "Name": "Region", "Status": "ACTIVE"}]})
        if name == "Accounts":
            return ok({"Accounts": ACCOUNTS})
        if name == "Items":
            return ok({"Items": []})
        if name == "Contacts":
            return ok({"Contacts": [{"ContactID": "c-1", "Name": "Acme", "ContactStatus": "ACTIVE"}] if page == 1 else []})
        if name == "Budgets":
            return ok({"Budgets": [{"BudgetID": "b-1", "Type": "OVERALL", "Description": "FY27"}]})
        if name == "Budgets/b-1":
            return ok({"Budgets": [{"BudgetID": "b-1", "Type": "OVERALL", "Description": "FY27", "BudgetLines": [
                {"AccountID": SALES, "AccountCode": "200", "BudgetBalances": [{"Period": "2026-09", "Amount": 1200.0},
                                                                              {"Period": "2026-10", "Amount": 1200.0}]}]}]})
        if name == "Invoices":
            if "where" in q and ("ACCREC" in q["where"] or "ACCPAY" in q["where"]):  # open invoices for aging
                kind = "ACCREC" if "ACCREC" in q["where"] else "ACCPAY"
                if page > 1 or kind == "ACCPAY":
                    return ok({"Invoices": []})
                return ok({"Invoices": [
                    {"InvoiceID": "inv-1", "Type": "ACCREC", "Contact": {"ContactID": "c-1", "Name": "Acme"},
                     "DueDate": ms(date(2026, 9, 20)), "AmountDue": 1000.0, "CurrencyRate": 1.0},
                    {"InvoiceID": "inv-2", "Type": "ACCREC", "Contact": {"ContactID": "c-1", "Name": "Acme"},
                     "DueDate": ms(date(2026, 12, 1)), "AmountDue": 160.0, "CurrencyRate": 0.8}]})
            if page > 1:
                return ok({"Invoices": []})
            return ok({"Invoices": [
                {"InvoiceID": "inv-1", "Type": "ACCREC", "InvoiceNumber": "INV-1", "Date": ms(date(2026, 9, 5)),
                 "DueDate": ms(date(2026, 10, 5)), "Contact": {"ContactID": "c-1", "Name": "Acme"},
                 "Status": "AUTHORISED", "Total": 1000.0, "AmountDue": 1000.0, "AmountPaid": 0.0,
                 "CurrencyCode": "NZD", "Reference": "September work"},
                {"InvoiceID": "bill-1", "Type": "ACCPAY", "InvoiceNumber": "BILL-1", "Date": ms(date(2026, 10, 1)),
                 "DueDate": ms(date(2026, 10, 31)), "Contact": {"ContactID": "v-1", "Name": "Landlord"},
                 "Status": "PAID", "Total": 600.0, "AmountDue": 0.0, "AmountPaid": 600.0,
                 "CurrencyCode": "NZD"}]})
        if name == "CreditNotes":
            return ok({"CreditNotes": [] if page > 1 else []})
        if name == "Payments":
            return ok({"Payments": [] if page > 1 else [
                {"PaymentID": "pay-1", "Date": ms(date(2026, 10, 3)), "Amount": 600.0,
                 "Status": "AUTHORISED", "CurrencyCode": "NZD", "Reference": "PAY-1",
                 "Invoice": {"Type": "ACCPAY", "Contact": {"ContactID": "v-1", "Name": "Landlord"}}}]})
        if name == "BankTransactions":
            return ok({"BankTransactions": [] if page > 1 else [
                {"BankTransactionID": "bt-1", "Type": "RECEIVE", "Date": ms(date(2026, 9, 30)), "Total": 250.0,
                 "Contact": {"ContactID": "c-1", "Name": "Acme"}, "Status": "AUTHORISED",
                 "CurrencyCode": "NZD", "Reference": "DEP-1"}]})
        if name == "Journals":
            if not self.journals_allowed:
                return httpx.Response(403, json={"Title": "Forbidden", "Detail": "AuthorizationUnsuccessful"})
            offset = int(q.get("offset", 0))
            return ok({"Journals": [j for j in self.journals if j["JournalNumber"] > offset][:100]})
        if name == "Reports/ProfitAndLoss":
            return ok({"Reports": [pnl_report([("30 Sep 26", {SALES: "1000.00"}), ("31 Oct 26", {SALES: "0.00", RENT: "600.00"})])]})
        if name == "Reports/BalanceSheet":
            return ok({"Reports": [{"ReportID": "BalanceSheet", "Rows": [
                {"RowType": "Header", "Cells": [cell(""), cell("30 Sep 2026"), cell("31 Oct 2026")]},
                {"RowType": "Section", "Title": "Assets", "Rows": [
                    {"RowType": "Row", "Cells": [cell("Accounts Receivable", AR), cell("1000.00", AR), cell("1000.00", AR)]}]}]}]})
        if name == "Reports/TrialBalance":
            return ok({"Reports": [TB]})
        return httpx.Response(404, json={"Message": f"unexpected {name}"})


def ok(body):
    return httpx.Response(200, json=body, headers={"X-DayLimit-Remaining": "900"})


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


@pytest.fixture
def xero():
    return FakeXero()


@pytest.fixture
def auth(xero):
    a = XeroAuth("client-1", MemorySecretStore(), httpx.Client(transport=httpx.MockTransport(xero)))
    a.exchange_code("code", "verifier", "http://localhost:8765/oauth/xero/callback")
    return a


def make_client(xero, auth):
    clock = Clock()
    return XeroClient(TENANT, "user-1", auth, httpx.Client(transport=httpx.MockTransport(xero)),
                      limiter=RateLimiter(per_minute=55, per_second=5, clock=clock, sleep=clock.sleep), sleep=clock.sleep)


# -- login ---------------------------------------------------------------------------


def test_authorize_url_uses_pkce_and_no_secret():
    q = parse_qs(urlparse(authorize_url("client-1", "http://localhost:8765/oauth/xero/callback", "st", "ch")).query)
    assert q["code_challenge_method"] == ["S256"] and q["code_challenge"] == ["ch"]
    assert "offline_access" in q["scope"][0] and "accounting.journals.read" in q["scope"][0]
    assert "client_secret" not in q


def test_login_is_stored_per_xero_user_and_rotates(xero, auth):
    assert auth.login("user-1").refresh_token == "rt-0"
    auth.invalidate_access("user-1")
    auth.access_token("user-1")
    assert auth.login("user-1").refresh_token == "rt-1"  # the rotated token was saved
    assert [c["tenantId"] for c in auth.connections("user-1")] == [TENANT]


def test_connections_can_be_limited_to_one_login(xero, auth):
    assert auth.login("user-1").auth_event_id == "event-1"
    # The same Xero user connects again and ticks one more organisation.
    xero.connections.append({"tenantId": "org-new", "tenantType": "ORGANISATION", "tenantName": "New",
                             "authEventId": "event-2"})
    second = auth.exchange_code("code-2", "verifier", "http://localhost:8765/oauth/xero/callback")
    assert second.auth_event_id == "event-2"
    assert [c["tenantId"] for c in auth.connections("user-1")] == [TENANT, "org-new"]
    assert [c["tenantId"] for c in auth.connections("user-1", second.auth_event_id)] == ["org-new"]
    sent = [r for r in xero.requests if r.url.path == "/connections"][-1]
    assert sent.url.params["authEventId"] == "event-2"
    # A refresh keeps the event id of the login.
    auth.invalidate_access("user-1")
    auth.access_token("user-1")
    assert auth.login("user-1").auth_event_id == "event-2"


def test_a_login_saved_before_event_ids_still_loads(auth):
    old = {"auth_id": "user-1", "refresh_token": "rt", "refresh_expires_at": 9e12, "client_id": "client-1"}
    auth.store.set("xero:user-1:login", json.dumps(old))
    assert auth.login("user-1").auth_event_id == ""


def test_expired_login(xero, auth):
    login = auth.login("user-1")
    login.refresh_expires_at = 0
    auth.store.set("xero:user-1:login", json.dumps(login.__dict__))
    auth.invalidate_access("user-1")
    with pytest.raises(XeroAuthError, match="60 days"):
        auth.access_token("user-1")


def test_jwt_claims():
    assert jwt_claims(jwt({"xero_userid": "u"})) == {"xero_userid": "u"}
    assert jwt_claims("not-a-jwt") == {}


# -- client ----------------------------------------------------------------------------


def test_parse_xero_date():
    assert parse_xero_date("/Date(1475625600000+0000)/") == date(2016, 10, 5)
    assert parse_xero_date("2026-10-01T00:00:00") == date(2026, 10, 1)
    assert parse_xero_date(None) is None


def test_client_limits(auth):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "7", "X-Rate-Limit-Problem": "minute"})
        if calls["n"] == 2:
            return httpx.Response(200, json={"Accounts": []}, headers={"X-DayLimit-Remaining": "40"})
        return httpx.Response(429, headers={"X-Rate-Limit-Problem": "day"})

    clock = Clock()
    client = XeroClient(TENANT, "user-1", auth, httpx.Client(transport=httpx.MockTransport(handler)),
                        limiter=RateLimiter(clock=clock, sleep=clock.sleep), sleep=clock.sleep)
    assert client.all("Accounts", "Accounts") == []
    assert clock.now - 1_000_000.0 >= 7  # waited as Retry-After said
    with pytest.raises(XeroDailyLimit, match="40"):  # stops before using the last calls
        client.all("Accounts", "Accounts")


def test_client_daily_limit_and_forbidden(auth):
    client = XeroClient(TENANT, "user-1", auth, httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(429, headers={"X-Rate-Limit-Problem": "day"}))))
    with pytest.raises(XeroDailyLimit):
        client.all("Accounts", "Accounts")
    forbidden = XeroClient(TENANT, "user-1", auth, httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(403, json={"Detail": "AuthorizationUnsuccessful"}))))
    with pytest.raises(XeroNotPermitted):
        list(forbidden.journals())
    # A second 401 right after a fresh token means "not allowed", not "logged out".
    unauthorized = XeroClient(TENANT, "user-1", auth, httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(401, json={"Title": "Unauthorized"}))))
    with pytest.raises(XeroNotPermitted):
        list(unauthorized.journals())


def test_paging_does_not_stop_on_a_short_page(auth):
    pages = {1: [{"ContactID": str(i)} for i in range(100)], 2: [{"ContactID": "last"}], 3: []}
    client = XeroClient(TENANT, "user-1", auth, httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"Contacts": pages[int(r.url.params["page"])]}))))
    assert len(list(client.paged("Contacts", "Contacts"))) == 101


# -- reports and journals ----------------------------------------------------------------


def test_pnl_request_plan():
    plan = pnl_requests(_months(date(2025, 1, 1), date(2026, 11, 30)))
    assert plan == [(date(2026, 11, 1), date(2026, 11, 30), 0), (date(2026, 10, 1), date(2026, 10, 31), 11),
                    (date(2025, 10, 1), date(2025, 10, 31), 9)]
    assert sum(p + 1 for _, _, p in plan) == 23


def test_reports_from_several_requests_merge():
    newer = pnl_report([("31 Oct 26", {SALES: "0.00", RENT: "600.00"})])
    older = pnl_report([("30 Sep 26", {SALES: "1000.00"})])
    rows = report_cell_rows([newer, older], "xero-t", "ProfitAndLoss", "k", "Accrual", "NZD")
    titles = sorted({(r["column_index"], r["column_title"]) for r in rows})
    assert titles == [(1, "30 Sep 26"), (2, "31 Oct 26")]
    sep = next(r for r in rows if r["row_ref"] == SALES and r["column_title"] == "30 Sep 26")
    assert sep["value_amount"] == Decimal("1000.00") and sep["column_start"] == date(2026, 9, 1)
    rent_sep = next(r for r in rows if r["row_ref"] == RENT and r["column_title"] == "30 Sep 26")
    assert rent_sep["value_amount"] is None  # rent only appears in October's report
    net = [r for r in rows if r["row_label"] == "Net Profit"]
    assert {r["row_kind"] for r in net} == {"summary"}
    to_table("report_cells", rows)


def test_trial_balance_uses_year_to_date_columns():
    accounts = {a["AccountID"]: a for a in ACCOUNTS}
    rows = trial_balance_rows(TB, "xero-t", accounts, date(2026, 10, 31), "NZD")
    by = {r["account_id"]: r for r in rows}
    assert by[SALES]["credit"] == Decimal("1100.00") and by[SALES]["classification"] == "Revenue"
    assert by[RENT]["debit"] == Decimal("600.00") and by[RENT]["account_code"] == "400"
    to_table("trial_balance", rows)


def test_aging_from_open_invoices():
    invoices = [{"Contact": {"ContactID": "c-1", "Name": "Acme"}, "DueDate": ms(date(2026, 9, 20)), "AmountDue": 1000.0},
                {"Contact": {"ContactID": "c-1", "Name": "Acme"}, "DueDate": ms(date(2026, 12, 1)), "AmountDue": 160.0,
                 "CurrencyRate": 0.8}]
    rows = aging_cells(invoices, "xero-t", "AgedReceivables", "k", date(2026, 10, 31), "NZD")
    acme = {r["column_title"]: r["value_amount"] for r in rows if r["row_ref"] == "c-1"}
    assert acme["31 - 60"] == Decimal("1000.00") and acme["Current"] == Decimal("200.00")  # 160 USD at 0.8
    total = {r["column_title"]: r["value_amount"] for r in rows if r["row_group"] == "GrandTotal"}
    assert total["Total"] == Decimal("1200.00")


def test_aging_detail_from_open_invoices():
    invoices = [
        {"InvoiceID": "inv-1", "InvoiceNumber": "INV-1", "Type": "ACCREC", "Date": ms(date(2026, 8, 1)),
         "Contact": {"ContactID": "c-1", "Name": "Acme"}, "DueDate": ms(date(2026, 9, 20)),
         "Total": 1000.0, "AmountDue": 1000.0},
        {"InvoiceID": "inv-2", "InvoiceNumber": "INV-2", "Type": "ACCREC", "Date": ms(date(2026, 11, 1)),
         "Contact": {"ContactID": "c-1", "Name": "Acme"}, "DueDate": ms(date(2026, 12, 1)),
         "Total": 160.0, "AmountDue": 160.0, "CurrencyRate": 0.8},
    ]
    rows = aging_detail_cells(invoices, "ACCREC", "xero-t", "AgedReceivableDetail", "k",
                              date(2026, 10, 31), "NZD")
    assert {r["row_ref"] for r in rows if r["row_kind"] == "data"} == {"inv-1", "inv-2"}
    total = {r["column_title"]: r["value_amount"] for r in rows if r["row_group"] == "GrandTotal"}
    assert total["Open Balance"] == Decimal("1200.00")
    assert any(r["row_group"] == "31 - 60 days past due" for r in rows)


def test_journal_lines():
    accounts = {a["AccountID"]: a for a in ACCOUNTS}
    rows = journal_rows(JOURNALS, "xero-t", "Maple", "NZD", accounts, [REGION],
                        {"inv-1": ("Customer", "c-1", "Acme")})
    sales = next(r for r in rows if r["account_id"] == SALES)
    assert (sales["credit"], sales["debit"], sales["amount"]) == (Decimal("1000.0000"), 0, Decimal("-1000.0000"))
    assert sales["account_classification"] == "Revenue" and sales["class_name"] == "North"
    assert (sales["contact_type"], sales["contact_name"], sales["transaction_type"]) == ("Customer", "Acme", "ACCREC")
    assert sales["source_ref"].startswith("xero:Journals/1#")
    to_table("general_ledger", rows)
    broken = json.loads(json.dumps(JOURNALS[:1]))
    broken[0]["JournalLines"][0]["NetAmount"] = 999.0
    with pytest.raises(Exception, match="does not balance"):
        journal_rows(broken, "xero-t", "Maple", "NZD", accounts, [], {})


# -- the connector -------------------------------------------------------------------------


def test_xero_is_a_connector(xero, auth):
    connector = XeroConnector(make_client(xero, auth))
    assert isinstance(connector, Connector)
    assert connector.tenant_id == f"xero-{TENANT}"
    settings = connector.company_settings()
    assert (settings.name, settings.home_currency, settings.fiscal_year_start_month) == ("Maple Florist Ltd", "NZD", 4)
    assert settings.multicurrency and settings.class_tracking and not settings.location_tracking


def test_pull_all(xero, auth, tmp_path):
    store = SnapshotStore(tmp_path)
    connector = XeroConnector(make_client(xero, auth))
    result = connector.pull_all(store, date(2026, 9, 1), date(2026, 10, 31))
    tenant = connector.tenant_id
    assert sorted(result["general_ledger"]) == ["Accrual.2026-09", "Accrual.2026-10"]
    _, ledger = store.read_current(tenant, "general_ledger")
    assert ledger.num_rows == 4
    assert sum(ledger.column("debit").to_pylist()) == sum(ledger.column("credit").to_pylist())
    customers = store.sql(tenant, "SELECT DISTINCT contact_name FROM general_ledger WHERE contact_name IS NOT NULL")
    assert sorted(customers.column("contact_name").to_pylist()) == ["Acme", "Landlord"]
    _, budget = store.read(tenant, "budget")
    assert budget.num_rows == 2 and budget.column("amount").to_pylist()[0] == Decimal("1200.0000")
    _, documents = store.read_current(tenant, "documents")
    found = {r["document_id"]: r for r in documents.to_pylist()}
    assert set(found) == {"Invoice:inv-1", "Invoice:bill-1", "Payment:pay-1", "BankTransaction:bt-1"}
    assert (found["Invoice:inv-1"]["document_type"], found["Invoice:inv-1"]["status"],
            found["Invoice:inv-1"]["contact_name"]) == ("Invoice", "Authorised", "Acme")
    assert (found["Invoice:bill-1"]["document_type"], found["Invoice:bill-1"]["amount_due"]) == \
        ("Bill", Decimal("0.0000"))
    assert found["Payment:pay-1"]["document_type"] == "Payment"
    assert found["BankTransaction:bt-1"]["document_type"] == "Receipt"
    reports = {i.params["report"] for i in store.current(tenant, "report_cells")}
    assert reports == {"ProfitAndLoss", "BalanceSheet", "AgedReceivables", "AgedReceivableDetail",
                       "AgedPayables", "AgedPayableDetail"}
    _, tb = store.read(tenant, "trial_balance")
    assert tb.num_rows == 3
    assert {i.partition for i in store.current(tenant, "master_data")} >= {"Account", "Contact", "Organisation"}
    pnl = [r for r in xero.requests if r.url.path.endswith("Reports/ProfitAndLoss")]
    assert [(r.url.params["fromDate"], r.url.params.get("periods")) for r in pnl] == [("2026-10-01", "1")]


def test_without_journals_everything_else_syncs(auth, tmp_path):
    xero = FakeXero(journals_allowed=False)
    store = SnapshotStore(tmp_path)
    connector = XeroConnector(make_client(xero, auth))
    result = connector.pull_all(store, date(2026, 9, 1), date(2026, 10, 31))
    assert result["general_ledger"] == {}
    assert "Advanced tier" in result["notes"][0]
    assert store.current(connector.tenant_id, "report_cells") and store.read(connector.tenant_id, "trial_balance")
    assert connector.changed_months(store, datetime.now(timezone.utc), datetime.now(timezone.utc)) is None


def test_incremental_uses_journal_numbers(xero, auth, tmp_path):
    store = SnapshotStore(tmp_path)
    connector = XeroConnector(make_client(xero, auth))
    connector.pull_all(store, date(2026, 9, 1), date(2026, 10, 31))
    xero.journals.append(journal(3, date(2026, 9, 28), "inv-1", "ACCREC", [
        (AR, "610", "CURRENT", "Accounts Receivable", -1000.0, []), (SALES, "200", "REVENUE", "Sales", 1000.0, [])]))
    later = XeroConnector(make_client(xero, auth))
    now = datetime.now(timezone.utc)
    assert later.changed_months(store, now - timedelta(hours=1), now) == {"2026-09"}
    offsets = [r.url.params["offset"] for r in xero.requests if r.url.path.endswith("/Journals")]
    assert offsets[-2:] == ["2", "3"]  # from the highest stored journal number
    result = later.pull_recent(store, ["2026-09", "2026-10"], date(2026, 9, 1), date(2026, 10, 31), date(2026, 10, 31))
    _, september = store.read(later.tenant_id, "general_ledger", partition="Accrual.2026-09")
    assert september.num_rows == 4  # the two stored lines plus the reversal
    assert sum(september.column("amount").to_pylist()) == 0
    info, created = result["general_ledger"]["Accrual.2026-10"]
    assert not created  # October did not change


def test_document_amounts_are_converted_to_the_base_currency():
    from yoraito_core.connectors.xero.documents import _invoice_rows

    rows = _invoice_rows([{"InvoiceID": "fx-1", "Type": "ACCREC", "InvoiceNumber": "FX-1",
                           "Date": ms(date(2026, 9, 5)), "Total": 1000.0, "AmountDue": 160.0,
                           "AmountPaid": 840.0, "CurrencyRate": 0.8, "CurrencyCode": "USD",
                           "Contact": {"ContactID": "c-1", "Name": "Acme"}}], "xero-t")
    row = rows[0]
    assert (row["total"], row["amount_due"], row["amount_paid"]) == (Decimal("1250.0000"), Decimal("200.0000"),
                                                                    Decimal("1050.0000"))
    assert row["currency"] == "USD" and row["exchange_rate"] == Decimal("0.80000000")


def test_overpayments_prepayments_batch_payments_and_quotes_become_documents():
    from yoraito_core.connectors.xero.documents import (
        _batch_payment_rows, _overpayment_rows, _prepayment_rows, _quote_rows,
    )

    contact = {"ContactID": "c-1", "Name": "Acme"}
    over = _overpayment_rows([{"OverpaymentID": "op-1", "Type": "RECEIVE-OVERPAYMENT",
                               "Date": ms(date(2026, 10, 1)), "Total": 100.0, "RemainingCredit": 40.0,
                               "Status": "AUTHORISED", "CurrencyCode": "NZD", "CurrencyRate": 1.0,
                               "Contact": contact}], "xero-t")[0]
    assert (over["document_type"], over["amount_due"], over["contact_type"]) == ("Overpayment", Decimal("40.0000"),
                                                                                "Customer")
    pre = _prepayment_rows([{"PrepaymentID": "pp-1", "Type": "SPEND-PREPAYMENT",
                             "Date": ms(date(2026, 10, 2)), "Total": 200.0, "RemainingCredit": 200.0,
                             "Contact": contact}], "xero-t")[0]
    assert (pre["document_type"], pre["contact_type"]) == ("Prepayment", "Vendor")
    batch = _batch_payment_rows([{"BatchPaymentID": "bp-1", "Date": ms(date(2026, 10, 3)),
                                  "TotalAmount": 300.0, "Status": "AUTHORISED"}], "xero-t")[0]
    assert (batch["document_type"], batch["total"]) == ("Batch Payment", Decimal("300.0000"))
    quote = _quote_rows([{"QuoteID": "q-1", "QuoteNumber": "Q-1", "Date": ms(date(2026, 10, 4)),
                          "ExpiryDate": ms(date(2026, 11, 3)), "Contact": contact, "Total": 500.0,
                          "Status": "SENT", "CurrencyCode": "NZD", "CurrencyRate": 1.0}], "xero-t")[0]
    assert (quote["document_type"], quote["document_number"], quote["contact_type"]) == ("Quote", "Q-1", "Customer")
