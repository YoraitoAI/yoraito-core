"""QuickBooks Online as a :class:`~yoraito_core.connectors.base.Connector`."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date, datetime

from ...storage import SnapshotStore
from ..base import CompanySettings, FullSyncRequired, ledger_months
from .client import CdcWindowExpired, QboClient
from .documents import pull_documents
from .pull import (
    company_settings,
    pull_all,
    pull_budgets,
    pull_general_ledger,
    pull_master_data,
    pull_reports,
    pull_trial_balance,
    tenant_id_for,
)

# Transactions that post to the general ledger and that CDC covers.
TRANSACTION_ENTITIES = [
    "JournalEntry", "Invoice", "SalesReceipt", "CreditMemo", "RefundReceipt", "Payment",
    "Bill", "BillPayment", "VendorCredit", "Purchase", "Deposit", "Transfer",
]


def _month_bounds(key: str) -> tuple[date, date]:
    start = date(int(key[:4]), int(key[5:7]), 1)
    nxt = date(start.year + start.month // 12, start.month % 12 + 1, 1)
    return start, date.fromordinal(nxt.toordinal() - 1)


class QuickBooksConnector:
    provider = "quickbooks"

    def __init__(self, client: QboClient) -> None:
        self.client = client
        self.account_id = client.realm_id
        self._settings: CompanySettings | None = None

    @property
    def tenant_id(self) -> str:
        return tenant_id_for(self.account_id)

    def company_settings(self) -> CompanySettings:
        if self._settings is None:
            self._settings = company_settings(self.client)
        return self._settings

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        result = pull_all(self.client, store, start, end, basis)
        self._settings = result["settings"]
        return result

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        settings = self.company_settings()
        master = pull_master_data(self.client, store)
        _, account_table = store.read(self.tenant_id, "master_data", partition="Account")
        accounts = {r["entity_id"]: json.loads(r["record_json"]) for r in account_table.to_pylist()}
        ledger: dict = {}
        for key in sorted(set(months)):
            start, stop = _month_bounds(key)
            ledger.update(pull_general_ledger(self.client, store, start, stop, basis, settings, accounts))
        keys = sorted(set(months))
        documents = (pull_documents(self.client, store, _month_bounds(keys[0])[0], _month_bounds(keys[-1])[1])
                     if keys else {})
        return {
            "settings": settings,
            "master_data": master,
            "budget": pull_budgets(self.client, store),
            "documents": documents,
            "general_ledger": ledger,
            "reports": pull_reports(self.client, store, history_start, end, basis),
            "trial_balance": pull_trial_balance(self.client, store, today, basis,
                                                settings.fiscal_year_start_month, accounts),
        }

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str]:
        """Months whose ledger changed, from QuickBooks' change data capture:
        each changed transaction's month, plus every month the stored ledger
        holds a changed or deleted transaction in."""
        try:
            result = self.client.cdc(TRANSACTION_ENTITIES, since, now=now)
        except CdcWindowExpired:
            raise FullSyncRequired("last sync is older than CDC's 30 days") from None
        if result.truncated:
            raise FullSyncRequired(f"CDC cut off {sorted(result.truncated)} at 1,000 objects")
        months: set[str] = set()
        ids: set[str] = set()
        for objects in result.changed.values():
            for obj in objects:
                ids.add(str(obj.get("Id")))
                if obj.get("TxnDate"):
                    months.add(obj["TxnDate"][:7])
        for gone in result.deleted.values():
            ids.update(str(i) for i in gone)
        return months | ledger_months(store, self.tenant_id, ids)
