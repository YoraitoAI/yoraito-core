"""What every accounting connector provides.

A connector reads one company (QuickBooks realm, Xero organisation, Zoho
organization, Tally company, ...) and writes the normalized tables from
:mod:`yoraito_core.ledger` into a :class:`~yoraito_core.storage.SnapshotStore`.
Everything downstream (the sync loop, templates, MCP tools, other Yoraito
tools) reads those tables and never needs to know which system they came from.

Connectors differ in how they find out what changed:

* QuickBooks has change data capture for the last 30 days;
* Xero numbers its journals, so new ones can be listed;
* Zoho cannot list ledger changes (its per-account transactions have no
  modified-since filter), and Tally has no change tracking at all.

``changed_months`` hides that: it returns the ledger months to pull again,
``None`` when the system cannot tell (the sync loop then re-pulls a recent
window), or raises :class:`FullSyncRequired`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol, runtime_checkable

from ..storage import SnapshotInfo, SnapshotStore

BASES = ("Accrual", "Cash")


class FullSyncRequired(Exception):
    """Incremental sync is not possible this time; pull everything."""


@dataclass(frozen=True)
class CompanySettings:
    name: str
    home_currency: str
    multicurrency: bool
    class_tracking: bool
    location_tracking: bool
    fiscal_year_start_month: int


@runtime_checkable
class Connector(Protocol):
    provider: str          # "quickbooks", "xero", ...
    account_id: str        # the company's id in that system

    @property
    def tenant_id(self) -> str:
        """Where the company's data lives in storage, e.g. ``qbo-<realm>``."""
        ...

    def company_settings(self) -> CompanySettings: ...

    def pull_all(self, store: SnapshotStore, start: date, end: date, basis: str = "Accrual") -> dict:
        """Everything for ``start``..``end``: master data, budgets, documents,
        the general ledger by month, reports and the trial balance at ``end``."""
        ...

    def pull_recent(self, store: SnapshotStore, months: Iterable[str], history_start: date, end: date,
                    today: date, basis: str = "Accrual") -> dict:
        """An incremental sync: master data, budgets, documents and reports for
        ``months`` (``YYYY-MM``), the trial balance, and the general ledger for
        those months only."""
        ...

    def changed_months(self, store: SnapshotStore, since: datetime, now: datetime) -> set[str] | None:
        """Ledger months changed since ``since``; ``None`` if the system cannot tell."""
        ...


def ledger_months(store: SnapshotStore, tenant_id: str, transaction_ids: Iterable[str]) -> set[str]:
    """Months (``YYYY-MM``) the stored general ledger holds these transactions in.

    A transaction whose date moved, or that was deleted, still sits in its old
    month until that month is pulled again; this finds those months.
    """
    ids = sorted({str(i) for i in transaction_ids})
    if not ids or not store.current(tenant_id, "general_ledger"):
        return set()
    placeholders = ",".join("?" for _ in ids)
    table = store.sql(
        tenant_id,
        f"SELECT DISTINCT strftime(transaction_date, '%Y-%m') AS m FROM general_ledger "  # nosec B608 - the ids are bound as ? parameters; only the placeholder count is formatted
        f"WHERE transaction_id IN ({placeholders})",
        ids,
    )
    return set(table.column("m").to_pylist())


def count_new_snapshots(result) -> int:
    """How many snapshots a pull result created (results nest dicts of ``(info, created)``)."""
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], SnapshotInfo):
        return int(result[1])
    if isinstance(result, dict):
        return sum(count_new_snapshots(v) for v in result.values())
    return 0
