from datetime import date, datetime, timedelta, timezone

import pytest

from test_quickbooks_pulls import REALM, TENANT, FakeCompany, client, company, gl_requests  # noqa: F401 (fixtures)
from yoraito_core.connectors.base import (
    CompanySettings,
    Connector,
    FullSyncRequired,
    count_new_snapshots,
    ledger_months,
)
from yoraito_core.connectors.quickbooks.connector import TRANSACTION_ENTITIES, QuickBooksConnector
from yoraito_core.storage import SnapshotStore

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def connector(client):
    return QuickBooksConnector(client)


def test_quickbooks_is_a_connector(connector):
    assert isinstance(connector, Connector)
    assert (connector.provider, connector.account_id, connector.tenant_id) == ("quickbooks", REALM, TENANT)
    settings = connector.company_settings()
    assert isinstance(settings, CompanySettings) and settings.fiscal_year_start_month == 4


def test_changed_months_from_cdc(connector, company, tmp_path):
    store = SnapshotStore(tmp_path)
    connector.pull_all(store, date(2026, 10, 1), date(2026, 10, 31))  # stores invoice 130 in October
    company.cdc_response = {"CDCResponse": [{"QueryResponse": [
        {"Bill": [{"Id": "300", "TxnDate": "2025-06-30"}]},
        {"Invoice": [{"Id": "130", "status": "Deleted"}]},
    ]}], "time": "2026-11-07T12:00:00Z"}
    assert connector.changed_months(store, NOW - timedelta(hours=1), NOW) == {"2025-06", "2026-10"}
    cdc = next(r for r in company.requests if r.url.path.endswith("/cdc"))
    assert cdc.url.params["entities"] == ",".join(TRANSACTION_ENTITIES)


def test_changed_months_requires_full_sync(connector, company, tmp_path):
    store = SnapshotStore(tmp_path)
    with pytest.raises(FullSyncRequired, match="30 days"):
        connector.changed_months(store, NOW - timedelta(days=31), NOW)
    company.cdc_response = {"CDCResponse": [{"QueryResponse": [
        {"Invoice": [{"Id": str(i), "TxnDate": "2026-10-01"} for i in range(1000)]}]}]}
    with pytest.raises(FullSyncRequired, match="1,000"):
        connector.changed_months(store, NOW - timedelta(hours=1), NOW)


def test_pull_recent_pulls_only_given_months(connector, company, tmp_path):
    store = SnapshotStore(tmp_path)
    result = connector.pull_recent(store, ["2026-10", "2026-09", "2026-10"], date(2026, 4, 1), date(2026, 11, 30),
                                   date(2026, 11, 7))
    assert sorted(result["general_ledger"]) == ["Accrual.2026-09", "Accrual.2026-10"]
    months = {(s[:7]) for s, _, _ in gl_requests(company)}
    assert months == {"2026-09", "2026-10"}
    assert count_new_snapshots({k: v for k, v in result.items() if k != "settings"}) > 0
    tb = next(r for r in company.requests if r.url.path.endswith("/reports/TrialBalance"))
    assert tb.url.params["end_date"] == "2026-11-07"


def test_ledger_months(connector, tmp_path):
    store = SnapshotStore(tmp_path)
    assert ledger_months(store, TENANT, ["130"]) == set()  # nothing stored yet
    connector.pull_all(store, date(2026, 10, 1), date(2026, 10, 31))
    assert ledger_months(store, TENANT, ["130", "999"]) == {"2026-10"}
    assert ledger_months(store, TENANT, []) == set()
