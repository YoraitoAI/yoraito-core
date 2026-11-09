"""Zoho Books as a :class:`~yoraito_core.connectors.base.Connector`."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date, datetime

from ...storage import SnapshotStore
from ..base import CompanySettings, FullSyncRequired
from .client import ZohoClient
from .pull import (
    accounts_by_id,
    company_settings,
    pull_all,
    pull_budgets,
    pull_general_ledger,
    pull_master_data,
    pull_reports,
    pull_trial_balance,
    tenant_id_for,
)


class ZohoConnector:
    provider = "zoho"

    def __init__(self, client: ZohoClient) -> None:
        self.client = client
        self.account_id = client.organization_id
        self._settings: CompanySettings | None = None

    @property
    def tenant_id(self) -> str:
        return tenant_id_for(self.account_id)

    def company_settings(self) -> CompanySettings:
        if self._settings is None:
            raw = company_settings(self.client)
            self._settings = CompanySettings(
                name=raw["name"],
                home_currency=raw["home_currency"],
                multicurrency=raw["multicurrency"],
                class_tracking=raw["class_tracking"],
                location_tracking=raw["location_tracking"],
                fiscal_year_start_month=raw["fiscal_year_start_month"],
            )
        return self._settings

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        result = pull_all(self.client, store, start, end, basis)
        self._settings = self.company_settings()
        return result

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        settings = self.company_settings()
        master = pull_master_data(self.client, store)
        accounts = accounts_by_id(self.client)
        ledger = pull_general_ledger(self.client, store, history_start, end, basis,
                                     settings.__dict__, accounts)
        return {
            "settings": settings,
            "master_data": master,
            "budget": pull_budgets(self.client, store),
            "general_ledger": ledger,
            "reports": pull_reports(self.client, store, history_start.isoformat(), end.isoformat(), basis),
            "trial_balance": pull_trial_balance(self.client, store, today, basis),
        }

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str] | None:
        """Zoho doesn't support change data capture. Return None (sync loop will
        re-pull recent months instead)."""
        return None
