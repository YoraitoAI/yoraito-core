import base64
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from conftest import load
from yoraito_core.connectors.quickbooks.auth import (
    DirectExchanger, QboAuthError, TokenSet, TokenVault, authorize_url,
)
from yoraito_core.connectors.quickbooks.client import CdcWindowExpired, QboClient, QboError
from yoraito_core.connectors.quickbooks.pull import fiscal_year_start, pull_trial_balance
from yoraito_core.connectors.quickbooks.reports import ReportError, trial_balance_rows
from yoraito_core.ratelimit import RateLimiter
from yoraito_core.secretstore import MemorySecretStore
from yoraito_core.storage import SnapshotStore

REALM = "9341453045571234"


def intuit_tokens(access="acc-1", refresh="ref-1"):
    return {"token_type": "bearer", "access_token": access, "refresh_token": refresh,
            "expires_in": 3600, "x_refresh_token_expires_in": 8_640_000}


class FakeIntuit:
    """Token endpoint plus a small QuickBooks API."""

    def __init__(self):
        self.token_calls = []
        self.api_calls = []
        self.refresh_counter = 0
        self.api_responses = []  # queue of (status, json, headers)
        self.valid_access = {"acc-1"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.platform.intuit.com":
            form = parse_qs(request.content.decode())
            self.token_calls.append((request.headers.get("authorization"), form))
            if form["grant_type"] == ["refresh_token"]:
                self.refresh_counter += 1
                access = f"acc-r{self.refresh_counter}"
                self.valid_access.add(access)
                return httpx.Response(200, json=intuit_tokens(access, f"ref-r{self.refresh_counter}"))
            return httpx.Response(200, json=intuit_tokens())
        self.api_calls.append(request)
        token = request.headers["authorization"].removeprefix("Bearer ")
        if token not in self.valid_access:
            return httpx.Response(401, json={"Fault": {"Error": [{"Message": "AuthenticationFailed", "code": "3200"}]}})
        status, body, headers = self.api_responses.pop(0)
        return httpx.Response(status, json=body, headers=headers or {})


@pytest.fixture
def intuit():
    return FakeIntuit()


@pytest.fixture
def http(intuit):
    return httpx.Client(transport=httpx.MockTransport(intuit))


def connected_vault(http, clock, access="acc-1"):
    vault = TokenVault(MemorySecretStore(), {"byo": DirectExchanger("cid", "secret", http, clock=clock)}, clock=clock)
    vault.save(TokenSet(access, "ref-1", clock() + 3600, clock() + 8_640_000, REALM), "sandbox", "byo")
    return vault


def make_client(http, vault, clock):
    return QboClient(REALM, vault, http, environment="sandbox",
                     limiter=RateLimiter(clock=clock, sleep=clock.sleep), sleep=clock.sleep)


# -- login -------------------------------------------------------------------------


def test_authorize_url():
    url = authorize_url("cid", "https://relay.example/qbo", "v1.n.8765")
    q = parse_qs(urlparse(url).query)
    assert url.startswith("https://appcenter.intuit.com/connect/oauth2?")
    assert q == {"client_id": ["cid"], "response_type": ["code"], "scope": ["com.intuit.quickbooks.accounting"],
                 "redirect_uri": ["https://relay.example/qbo"], "state": ["v1.n.8765"]}


def test_direct_exchange_uses_basic_auth(intuit, http, clock):
    tokens = DirectExchanger("cid", "secret", http, clock=clock).exchange_code("the-code", "https://r/qbo", REALM)
    auth, form = intuit.token_calls[0]
    assert auth == "Basic " + base64.b64encode(b"cid:secret").decode()
    assert form == {"grant_type": ["authorization_code"], "code": ["the-code"], "redirect_uri": ["https://r/qbo"]}
    assert tokens.access_expires_at == clock() + 3600
    assert tokens.realm_id == REALM


def test_vault_refreshes_and_stores_rotated_refresh_token(http, clock):
    vault = connected_vault(http, clock)
    assert vault.access_token(REALM) == "acc-1"
    clock.now += 3400  # inside the five-minute margin
    assert vault.access_token(REALM) == "acc-r1"
    assert vault.connection(REALM).refresh_token == "ref-r1"


def test_vault_refuses_expired_login(http, clock):
    vault = connected_vault(http, clock)
    clock.now += 8_640_001
    with pytest.raises(QboAuthError, match="expired"):
        vault.access_token(REALM)


def test_access_token_not_persisted(http, clock):
    store = MemorySecretStore()
    vault = TokenVault(store, {"byo": DirectExchanger("cid", "secret", http, clock=clock)}, clock=clock)
    vault.save(TokenSet("acc-SECRET", "ref-1", clock() + 3600, clock() + 100, REALM), "sandbox", "byo")
    assert "acc-SECRET" not in json.dumps(store._values)


# -- API client ----------------------------------------------------------------------


def test_query_all_pages(intuit, http, clock):
    page1 = [{"Id": str(i)} for i in range(1000)]
    page2 = [{"Id": "x"}]
    intuit.api_responses += [(200, {"QueryResponse": {"Account": page1}}, None),
                             (200, {"QueryResponse": {"Account": page2}}, None)]
    rows = list(make_client(http, connected_vault(http, clock), clock).query_all("Account"))
    assert len(rows) == 1001
    queries = [r.url.params["query"] for r in intuit.api_calls]
    assert queries == ["SELECT * FROM Account STARTPOSITION 1 MAXRESULTS 1000",
                       "SELECT * FROM Account STARTPOSITION 1001 MAXRESULTS 1000"]
    assert all(r.url.params["minorversion"] == "75" for r in intuit.api_calls)
    assert intuit.api_calls[0].url.host == "sandbox-quickbooks.api.intuit.com"


def test_query_rejects_injection(http, clock):
    client = make_client(http, connected_vault(http, clock), clock)
    with pytest.raises(ValueError):
        list(client.query_all("Account; DROP"))


def test_401_refreshes_once(intuit, http, clock):
    vault = connected_vault(http, clock, access="acc-stale")
    vault._access[REALM] = ("acc-stale", clock() + 3600)
    intuit.api_responses.append((200, {"QueryResponse": {"Account": []}}, None))
    list(make_client(http, vault, clock).query_all("Account"))
    assert intuit.refresh_counter == 1
    assert len(intuit.api_calls) == 2


def test_429_waits_and_retries(intuit, http, clock):
    intuit.api_responses += [(429, {"Fault": {}}, None), (200, {"QueryResponse": {"Account": []}}, None)]
    list(make_client(http, connected_vault(http, clock), clock).query_all("Account"))
    assert 60 in clock.slept


def test_error_carries_intuit_tid(intuit, http, clock):
    fault = {"Fault": {"Error": [{"Message": "Invalid query", "Detail": "bad field", "code": "4000"}]}}
    intuit.api_responses.append((400, fault, {"intuit_tid": "tid-123"}))
    with pytest.raises(QboError) as err:
        list(make_client(http, connected_vault(http, clock), clock).query_all("Account"))
    assert err.value.intuit_tid == "tid-123"
    assert "Invalid query" in str(err.value)


def test_cdc(intuit, http, clock):
    now = datetime(2026, 11, 6, tzinfo=timezone.utc)
    body = {"CDCResponse": [{"QueryResponse": [
        {"Invoice": [{"Id": "1"}, {"Id": "2", "status": "Deleted"}]},
        {"Bill": [{"Id": str(i)} for i in range(1000)]},
    ]}], "time": "2026-11-06T00:00:00Z"}
    intuit.api_responses.append((200, body, None))
    client = make_client(http, connected_vault(http, clock), clock)
    result = client.cdc(["Invoice", "Bill"], now - timedelta(days=1), now=now)
    assert [o["Id"] for o in result.changed["Invoice"]] == ["1"]
    assert result.deleted["Invoice"] == ["2"]
    assert result.truncated == {"Bill"}
    assert intuit.api_calls[0].url.params["entities"] == "Invoice,Bill"


def test_cdc_window_and_unsupported(http, clock):
    now = datetime(2026, 11, 6, tzinfo=timezone.utc)
    client = make_client(http, connected_vault(http, clock), clock)
    with pytest.raises(CdcWindowExpired):
        client.cdc(["Invoice"], now - timedelta(days=30), now=now)
    with pytest.raises(ValueError, match="TaxCode"):
        client.cdc(["TaxCode"], now - timedelta(days=1), now=now)


# -- reports and pulls ---------------------------------------------------------------


def accounts():
    return {a["Id"]: a for a in load("qbo_accounts.json")["QueryResponse"]["Account"]}


def test_trial_balance_rows_from_intuit_shape():
    rows = trial_balance_rows(load("qbo_trial_balance.json"), "qbo-1", accounts(), date(2026, 10, 31))
    assert len(rows) == 8
    checking = rows[0]
    assert (checking["account_id"], checking["account_code"], checking["account_type"]) == ("35", "1000", "Bank")
    assert checking["debit"] == Decimal("48150.25") and checking["credit"] == 0
    meals = next(r for r in rows if r["account_id"] == "13")
    assert meals["account_name"] == "Travel:Meals and Entertainment"
    assert meals["debit"] == Decimal("1000.00")
    assert meals["source_ref"] == "qbo:reports/TrialBalance?end_date=2026-10-31#row=7"
    inactive = next(r for r in rows if r["account_id"] == "90")
    assert inactive["account_type"] == "Fixed Asset"


def test_trial_balance_total_mismatch_is_an_error():
    report = load("qbo_trial_balance.json")
    report["Rows"]["Row"][0]["ColData"][1]["value"] = "48150.26"
    with pytest.raises(ReportError, match="report total"):
        trial_balance_rows(report, "qbo-1", accounts(), date(2026, 10, 31))


def test_trial_balance_no_data():
    report = load("qbo_trial_balance.json")
    report["Header"]["Option"] = [{"Name": "NoReportData", "Value": "true"}]
    assert trial_balance_rows(report, "qbo-1", {}, date(2026, 10, 31)) == []


def test_fiscal_year_start():
    assert fiscal_year_start(date(2026, 10, 31), 1) == date(2026, 1, 1)
    assert fiscal_year_start(date(2026, 3, 31), 4) == date(2025, 4, 1)
    assert fiscal_year_start(date(2026, 4, 1), 4) == date(2026, 4, 1)


def test_pull_trial_balance_end_to_end(intuit, http, clock, tmp_path):
    intuit.api_responses += [(200, load("qbo_trial_balance.json"), None), (200, load("qbo_accounts.json"), None)]
    store = SnapshotStore(tmp_path)
    info, created = pull_trial_balance(make_client(http, connected_vault(http, clock), clock), store,
                                       date(2026, 10, 31), fiscal_year_start_month=1)
    assert created and info.row_count == 8 and info.tenant_id == f"qbo-{REALM}"
    report_call, account_call = intuit.api_calls
    assert report_call.url.path.endswith("/reports/TrialBalance")
    assert report_call.url.params["start_date"] == "2026-01-01"
    assert "Active IN (true, false)" in account_call.url.params["query"]
