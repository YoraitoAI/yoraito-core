"""pull_all against a fake QuickBooks company: what is requested and what is stored."""

import json
import re
from datetime import date
from decimal import Decimal

import httpx
import pytest

from conftest import load
from qbo_reports import BUDGET_QUERY, balance_sheet, empty_report, gl_report, pnl_monthly
from yoraito_core.connectors.quickbooks.auth import DirectExchanger, TokenSet, TokenVault
from yoraito_core.connectors.quickbooks.client import QboClient
from yoraito_core.connectors.quickbooks.pull import months, pull_all, pull_general_ledger, report_key
from yoraito_core.ratelimit import RateLimiter
from yoraito_core.secretstore import MemorySecretStore
from yoraito_core.storage import SnapshotStore

REALM = "4620816365225841"
TENANT = f"qbo-{REALM}"


class FakeCompany:
    def __init__(self, september_too_large=True):
        self.requests: list[httpx.Request] = []
        self.september_too_large = september_too_large
        self.cdc_response: dict = {"CDCResponse": [{"QueryResponse": [{}]}], "time": "2026-11-07T12:00:00Z"}
        self.entities = {
            "Account": load("qbo_accounts.json")["QueryResponse"]["Account"],
            "Customer": [{"Id": "58", "DisplayName": "Acme", "Active": True}],
            "Vendor": [{"Id": "61", "DisplayName": "Landlord LLC", "Active": False}],
            "Class": [{"Id": "5000000000000123", "Name": "West", "Active": True}],
            "Department": [{"Id": "2", "Name": "Denver", "Active": True}],
            "Budget": BUDGET_QUERY["QueryResponse"]["Budget"],
            "Invoice": [{"Id": "9001", "DocNumber": "INV-9001", "TxnDate": "2026-09-20",
                         "DueDate": "2026-10-20", "CustomerRef": {"value": "58", "name": "Acme"},
                         "TotalAmt": 1200.0, "Balance": 1200.0, "CurrencyRef": {"value": "USD"},
                         "ExchangeRate": 1.0, "Memo": "September work",
                         "MetaData": {"CreateTime": "2026-09-20T09:00:00-07:00",
                                      "LastUpdatedTime": "2026-09-20T09:00:00-07:00"}}],
            "Bill": [{"Id": "9100", "DocNumber": "BILL-9100", "TxnDate": "2026-10-01",
                      "DueDate": "2026-10-31", "VendorRef": {"value": "61", "name": "Landlord LLC"},
                      "TotalAmt": 500.0, "Balance": 0.0, "CurrencyRef": {"value": "USD"}}],
            "Payment": [{"Id": "9200", "PaymentRefNum": "PAY-9200", "TxnDate": "2026-10-05",
                         "CustomerRef": {"value": "58", "name": "Acme"}, "TotalAmt": 1200.0,
                         "CurrencyRef": {"value": "USD"}}],
            "Transfer": [{"Id": "9300", "TxnDate": "2026-09-30", "Amount": 100.0,
                          "FromAccountRef": {"value": "35"}, "ToAccountRef": {"value": "36"}}],
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, q = request.url.path, request.url.params
        if path.endswith(f"/companyinfo/{REALM}"):
            return httpx.Response(200, json={"CompanyInfo": {"CompanyName": "Cobalt Ridge", "Country": "US",
                                                             "FiscalYearStartMonth": "April"}})
        if path.endswith("/preferences"):
            return httpx.Response(200, json={"Preferences": {
                "AccountingInfoPrefs": {"ClassTrackingPerTxnLine": True, "TrackDepartments": True},
                "CurrencyPrefs": {"MultiCurrencyEnabled": False, "HomeCurrency": {"value": "USD"}},
            }})
        if path.endswith("/cdc"):
            return httpx.Response(200, json=self.cdc_response)
        if path.endswith("/query"):
            entity = re.match(r"SELECT \* FROM (\w+)", q["query"]).group(1)
            return httpx.Response(200, json={"QueryResponse": {entity: self.entities.get(entity, [])}})
        name = path.rsplit("/", 1)[-1]
        if name == "GeneralLedger":
            start, end = q["start_date"], q["end_date"]
            if start == "2026-10-01":
                return httpx.Response(200, json=gl_report())
            if (start, end) == ("2026-09-01", "2026-09-30") and self.september_too_large:
                return httpx.Response(400, json={"Fault": {"Error": [{"Message": "Report too large", "code": "10000"}]}})
            return httpx.Response(200, json=empty_report("GeneralLedger", start, end))
        if name == "ProfitAndLoss":
            return httpx.Response(200, json=pnl_monthly())
        if name == "BalanceSheet":
            return httpx.Response(200, json=balance_sheet())
        if name == "TrialBalance":
            report = load("qbo_trial_balance.json")
            report["Header"]["EndPeriod"] = q["end_date"]
            return httpx.Response(200, json=report)
        return httpx.Response(200, json=empty_report(name, q.get("start_date", ""), q.get("end_date", "")))


@pytest.fixture
def company():
    return FakeCompany()


@pytest.fixture
def client(company, clock):
    http = httpx.Client(transport=httpx.MockTransport(company))
    vault = TokenVault(MemorySecretStore(), {"byo": DirectExchanger("id", "secret", http, clock=clock)}, clock=clock)
    vault.save(TokenSet("acc", "ref", clock() + 3600, clock() + 8_640_000, REALM), "sandbox", "byo")
    return QboClient(REALM, vault, http, environment="sandbox", limiter=RateLimiter(clock=clock, sleep=clock.sleep),
                     sleep=clock.sleep)


def gl_requests(company):
    return [(r.url.params["start_date"], r.url.params["end_date"], r.url.params["columns"])
            for r in company.requests if r.url.path.endswith("/reports/GeneralLedger")]


def test_months_cover_the_range():
    assert months(date(2026, 11, 15), date(2027, 1, 3)) == [
        (date(2026, 11, 15), date(2026, 11, 30)), (date(2026, 12, 1), date(2026, 12, 31)),
        (date(2027, 1, 1), date(2027, 1, 3))]


def test_pull_all(company, client, tmp_path):
    store = SnapshotStore(tmp_path)
    result = pull_all(client, store, date(2026, 9, 10), date(2026, 10, 20))

    settings = result["settings"]
    assert (settings.name, settings.fiscal_year_start_month, settings.class_tracking) == ("Cobalt Ridge", 4, True)

    # Whole months are pulled even though the range starts and ends mid-month;
    # September was too large in one request and was split in halves.
    requests = gl_requests(company)
    assert [(s, e) for s, e, _ in requests] == [
        ("2026-09-01", "2026-09-30"), ("2026-09-01", "2026-09-15"), ("2026-09-16", "2026-09-30"),
        ("2026-10-01", "2026-10-31")]
    columns = requests[0][2].split(",")
    assert {"klass_name", "dept_name", "debt_amt", "credit_amt"} <= set(columns)

    infos, ledger = store.read_current(TENANT, "general_ledger")
    assert [i.partition for i in infos] == ["Accrual.2026-09", "Accrual.2026-10"]
    assert ledger.num_rows == 7
    assert sum(ledger.column("debit").to_pylist()) == sum(ledger.column("credit").to_pylist()) == Decimal("3475.0000")

    entity_types = {i.partition for i in store.current(TENANT, "master_data")}
    assert {"Account", "Customer", "Vendor", "Class", "Department", "CompanyInfo"} <= entity_types
    inactive_queries = [r.url.params["query"] for r in company.requests
                        if r.url.path.endswith("/query") and "Active IN (true, false)" in r.url.params["query"]]
    assert any(q.startswith("SELECT * FROM Vendor ") for q in inactive_queries)
    assert any(q.startswith("SELECT * FROM Budget ") for q in inactive_queries)

    _, budget = store.read(TENANT, "budget")
    assert budget.num_rows == 3

    _, documents = store.read_current(TENANT, "documents")
    assert documents.num_rows == 4
    found = {r["document_id"]: r for r in documents.to_pylist()}
    invoice = found["Invoice:9001"]
    assert (invoice["document_type"], invoice["document_number"], invoice["contact_name"], invoice["status"]) == \
        ("Invoice", "INV-9001", "Acme", "Open")
    assert (invoice["total"], invoice["amount_due"], invoice["currency"]) == (Decimal("1200"), Decimal("1200"), "USD")
    assert found["Bill:9100"]["status"] == "Paid"
    assert found["Payment:9200"]["status"] == "Posted"
    assert found["Transfer:9300"]["document_type"] == "Transfer"
    assert {i.partition for i in store.current(TENANT, "documents")} == {"2026-09", "2026-10"}

    report_partitions = {i.partition for i in store.current(TENANT, "report_cells")}
    pnl_key = report_key("ProfitAndLoss", start_date="2026-09-10", end_date="2026-10-20",
                         summarize_column_by="Month", accounting_method="Accrual")
    assert pnl_key in report_partitions
    assert len(report_partitions) == 7

    tb_request = next(r for r in company.requests if r.url.path.endswith("/reports/TrialBalance"))
    assert tb_request.url.params["start_date"] == "2026-04-01"  # fiscal year starts in April

    # One query across datasets: ledger lines with their customer from master data.
    joined = store.sql(TENANT, """
        SELECT g.transaction_id, sum(g.debit) AS debit, m.name AS customer
        FROM general_ledger g JOIN master_data m
          ON m.entity_type = 'Customer' AND m.entity_id = g.contact_id
        GROUP BY ALL ORDER BY 1""")
    assert joined.to_pylist() == [{"transaction_id": "130", "debit": Decimal("1000.0000"), "customer": "Acme"}]


def test_repulling_a_month_keeps_the_others(company, client, tmp_path):
    store = SnapshotStore(tmp_path)
    pull_general_ledger(client, store, date(2026, 9, 1), date(2026, 10, 31))
    first = {i.partition: i.snapshot_id for i in store.current(TENANT, "general_ledger")}
    company.september_too_large = False
    result = pull_general_ledger(client, store, date(2026, 10, 1), date(2026, 10, 31))
    assert list(result) == ["Accrual.2026-10"]
    info, created = result["Accrual.2026-10"]
    assert not created  # same content: no new snapshot
    assert {i.partition: i.snapshot_id for i in store.current(TENANT, "general_ledger")} == first


def test_report_key_is_a_safe_partition_name():
    key = report_key("AgedReceivables", report_date="2026-10-31")
    assert key == "AgedReceivables.report_date-2026-10-31"
    assert re.match(r"^[A-Za-z0-9_.-]+$", report_key("X", columns="a,b c"))


def test_master_data_record_kept_whole(client, tmp_path):
    store = SnapshotStore(tmp_path)
    pull_all(client, store, date(2026, 10, 1), date(2026, 10, 31))
    _, accounts = store.read(TENANT, "master_data", partition="Account")
    meals = next(r for r in accounts.to_pylist() if r["entity_id"] == "13")
    assert json.loads(meals["record_json"])["FullyQualifiedName"] == "Travel:Meals and Entertainment"
