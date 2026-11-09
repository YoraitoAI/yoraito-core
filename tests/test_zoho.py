"""Zoho Books connector against a fake Zoho in the shapes Zoho's API reference shows."""

import json
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest

from yoraito_core.connectors.base import Connector
from yoraito_core.connectors.zoho.auth import DirectExchanger, ZohoAuthError, authorize_url
from yoraito_core.connectors.zoho.client import ZohoClient
from yoraito_core.connectors.zoho.connector import ZohoConnector
from yoraito_core.connectors.zoho.pull import company_settings, tenant_id_for, pull_master_data, pull_all
from yoraito_core.connectors.zoho.reports import trial_balance_rows, journal_rows, _decimal
from yoraito_core.ledger import to_table
from yoraito_core.secretstore import MemorySecretStore
from yoraito_core.storage import SnapshotStore


ORG_ID = "123456789"
TENANT = f"zoho-{ORG_ID}"


class FakeZoho:
    """A minimal fake Zoho Books API."""

    def __init__(self):
        self.access_token = "fake-access-token"
        self.organization_id = ORG_ID
        self.api_domain = "https://www.zohoapis.com"

    def handle(self, method, path, params=None, json_body=None):
        if path == "organizations":
            return {"code": 0, "message": "success", "organizations": [
                {"organization_id": ORG_ID, "name": "Test Org", "currency_code": "USD",
                 "is_multi_currency_enabled": False}
            ]}
        if path == "chartofaccounts":
            return {"code": 0, "message": "success", "chartofaccounts": [
                {"account_id": "acc-1", "account_name": "Cash", "account_code": "1000",
                 "account_type": "asset", "is_active": True},
                {"account_id": "acc-2", "account_name": "Revenue", "account_code": "4000",
                 "account_type": "income", "is_active": True},
                {"account_id": "acc-3", "account_name": "Expenses", "account_code": "5000",
                 "account_type": "expense", "is_active": True},
            ]}
        if path == "contacts":
            return {"code": 0, "message": "success", "contacts": [
                {"contact_id": "cust-1", "contact_name": "Acme Corp", "status": "active"},
                {"contact_id": "vend-1", "contact_name": "Supplier Inc", "status": "active"},
            ]}
        if path == "items":
            return {"code": 0, "message": "success", "items": [
                {"item_id": "item-1", "name": "Widget", "sku": "W-001", "status": "active"}
            ]}
        if path == "reports/trialbalance":
            return {"code": 0, "message": "success", "trialbalance": {
                "accounts": [
                    {"account_id": "acc-1", "account_name": "Cash", "account_code": "1000",
                     "account_type": "asset", "debit": "10000.00", "credit": "0.00", "balance": "10000.00"},
                    {"account_id": "acc-2", "account_name": "Revenue", "account_code": "4000",
                     "account_type": "income", "debit": "0.00", "credit": "5000.00", "balance": "-5000.00"},
                    {"account_id": "acc-3", "account_name": "Expenses", "account_code": "5000",
                     "account_type": "expense", "debit": "3000.00", "credit": "0.00", "balance": "3000.00"},
                ]
            }}
        if path == "journals":
            return {"code": 0, "message": "success", "journals": [
                {"journal_id": "j-1", "journal_date": "2026-10-15", "journal_number": "J-001",
                 "journal_lines": [
                     {"journal_line_id": "jl-1", "account_id": "acc-2", "debit_amount": "0", "credit_amount": "5000",
                      "description": "Revenue entry", "contact_name": "Acme Corp"},
                     {"journal_line_id": "jl-2", "account_id": "acc-1", "debit_amount": "5000", "credit_amount": "0",
                      "description": "Revenue entry", "contact_name": "Acme Corp"},
                 ]},
            ]}
        if path == "budgets":
            return {"code": 0, "message": "success", "budgets": []}
        if path.startswith("reports/"):
            return {"code": 0, "message": "success", "report": {"sections": []}}
        return {"code": 0, "message": "success"}


class FakeHttp:
    def __init__(self, fake: FakeZoho):
        self.fake = fake

    def get(self, url, headers=None, params=None, timeout=None):
        path = url.replace("https://www.zohoapis.com/books/v3/", "")
        data = self.fake.handle("GET", path, params)
        resp = httpx.Response(200, json=data)
        return resp

    def post(self, url, headers=None, data=None, json=None, auth=None, timeout=None):
        return httpx.Response(200, json={"code": 0, "message": "success"})


@pytest.fixture
def fake_zoho():
    return FakeZoho()


@pytest.fixture
def client(fake_zoho):
    http = FakeHttp(fake_zoho)
    return ZohoClient("fake-token", ORG_ID, http=http)


@pytest.fixture
def store(tmp_path):
    return SnapshotStore(tmp_path / "storage")


@pytest.fixture
def connector(client, store):
    return ZohoConnector(client)


def test_zoho_meets_connector_interface(connector):
    assert isinstance(connector, Connector)
    assert connector.provider == "zoho"
    assert connector.account_id == ORG_ID
    assert connector.tenant_id == f"zoho-{ORG_ID}"


def test_company_settings(connector):
    settings = connector.company_settings()
    assert settings.name == "Test Org"
    assert settings.home_currency == "USD"
    assert settings.multicurrency is False


def test_pull_master_data(connector, store):
    result = connector.pull_master_data(store) if hasattr(connector, 'pull_master_data') else None
    # pull_master_data is on the pull module, not connector
    from yoraito_core.connectors.zoho.pull import pull_master_data
    result = pull_master_data(connector.client, store)
    assert "Account" in result
    assert "Contact" in result
    assert "Item" in result
    assert "Organization" in result


def test_accounts_by_id(connector):
    from yoraito_core.connectors.zoho.pull import accounts_by_id
    accounts = accounts_by_id(connector.client)
    assert "acc-1" in accounts
    assert accounts["acc-1"]["account_name"] == "Cash"


def test_pull_trial_balance(connector, store):
    from yoraito_core.connectors.zoho.pull import pull_trial_balance
    from datetime import date
    result = pull_trial_balance(connector.client, store, date(2026, 10, 31))
    assert result is not None
    info, created = result
    assert info.row_count == 3


def test_pull_all(connector, store):
    from datetime import date
    result = connector.pull_all(store, date(2026, 1, 1), date(2026, 10, 31))
    assert "settings" in result
    assert "master_data" in result
    assert "trial_balance" in result
    assert "reports" in result


def test_changed_months_returns_none(connector, store):
    from datetime import datetime, timezone
    result = connector.changed_months(store, datetime(2026, 10, 1, tzinfo=timezone.utc), datetime(2026, 10, 31, tzinfo=timezone.utc))
    assert result is None


def test_tenant_id(connector):
    assert connector.tenant_id == f"zoho-{ORG_ID}"


def test_pull_general_ledger(connector, store):
    from yoraito_core.connectors.zoho.pull import pull_general_ledger
    from datetime import date
    result = pull_general_ledger(connector.client, store, date(2026, 10, 1), date(2026, 10, 31))
    assert isinstance(result, dict)


def test_trial_balance_rows():
    from yoraito_core.connectors.zoho.reports import trial_balance_rows
    from datetime import date
    report = {"trialbalance": {"accounts": [
        {"account_id": "a1", "account_name": "Cash", "account_code": "1000",
         "account_type": "asset", "debit": "1000", "credit": "0", "balance": "1000"},
    ]}}
    rows = trial_balance_rows(report, "zoho-123", {}, date(2026, 10, 31))
    assert len(rows) == 1
    assert rows[0]["account_name"] == "Cash"
    assert rows[0]["debit"] == Decimal("1000")


def test_journal_rows():
    from yoraito_core.connectors.zoho.reports import journal_rows
    from decimal import Decimal
    journals = [{"journal_id": "j-1", "journal_date": "2026-10-15", "journal_number": "J-001",
                 "journal_lines": [
                     {"journal_line_id": "jl-1", "account_id": "acc-1", "debit_amount": "5000", "credit_amount": "0",
                      "description": "Revenue entry", "contact_name": "Acme"},
                 ]}]
    accounts = {"acc-1": {"account_name": "Revenue", "account_code": "4000", "account_type": "income"}}
    rows = journal_rows(journals, "zoho-123", "Test Org", "USD", accounts, [], {})
    assert len(rows) == 1
    assert rows[0]["account_name"] == "Revenue"
    assert rows[0]["debit"] == Decimal("5000")
