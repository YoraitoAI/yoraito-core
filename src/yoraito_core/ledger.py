"""The normalized ledger tables every Yoraito tool reads.

``GENERAL_LEDGER`` follows the PRD's ``general_ledger`` table and adds the
dimensions and currency fields QuickBooks needs (class, location, department,
foreign amount and rate). ``TRIAL_BALANCE`` is one row per account per as-of
date, as the source reports it.

Every row carries ``source_ref``: where the value came from in the source
system (report and row, or entity and id). Lineage and evidence build on it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal

import pyarrow as pa

AMOUNT = pa.decimal128(18, 4)

TRIAL_BALANCE = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("source_system", pa.string(), nullable=False),
        pa.field("as_of", pa.date32(), nullable=False),
        pa.field("account_id", pa.string(), nullable=False),
        pa.field("account_code", pa.string()),
        pa.field("account_name", pa.string(), nullable=False),
        pa.field("account_type", pa.string()),
        pa.field("classification", pa.string()),
        pa.field("debit", AMOUNT, nullable=False),
        pa.field("credit", AMOUNT, nullable=False),
        pa.field("currency", pa.string(), nullable=False),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

GENERAL_LEDGER = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("source_system", pa.string(), nullable=False),
        pa.field("transaction_id", pa.string(), nullable=False),
        pa.field("transaction_type", pa.string(), nullable=False),
        pa.field("line_item_id", pa.string(), nullable=False),
        pa.field("transaction_date", pa.date32(), nullable=False),
        pa.field("posting_date", pa.timestamp("us", tz="UTC")),
        pa.field("doc_number", pa.string()),
        pa.field("account_id", pa.string(), nullable=False),
        pa.field("account_code", pa.string()),
        pa.field("account_name", pa.string(), nullable=False),
        pa.field("account_type", pa.string(), nullable=False),
        pa.field("account_sub_type", pa.string()),
        pa.field("debit", AMOUNT, nullable=False),
        pa.field("credit", AMOUNT, nullable=False),
        pa.field("amount", AMOUNT, nullable=False),
        pa.field("currency", pa.string(), nullable=False),
        pa.field("exchange_rate", pa.decimal128(18, 8)),
        pa.field("home_amount", AMOUNT),
        pa.field("entity_name", pa.string(), nullable=False),
        pa.field("contact_type", pa.string()),
        pa.field("contact_id", pa.string()),
        pa.field("contact_name", pa.string()),
        pa.field("class_id", pa.string()),
        pa.field("class_name", pa.string()),
        pa.field("location_id", pa.string()),
        pa.field("location_name", pa.string()),
        pa.field("memo", pa.string()),
        pa.field("is_deleted", pa.bool_(), nullable=False),
        pa.field("updated_at", pa.timestamp("us", tz="UTC")),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

DATASETS: dict[str, pa.Schema] = {
    "trial_balance": TRIAL_BALANCE,
    "general_ledger": GENERAL_LEDGER,
}


def to_table(dataset: str, rows: Iterable[Mapping]) -> pa.Table:
    """Build a typed table, failing loudly on a missing required column."""
    schema = DATASETS[dataset]
    rows = list(rows)
    columns = {}
    for field in schema:
        values = [row.get(field.name) for row in rows]
        if not field.nullable and any(v is None for v in values):
            raise ValueError(f"{dataset}.{field.name} is required")
        if pa.types.is_decimal(field.type):
            values = [v if v is None or isinstance(v, Decimal) else Decimal(str(v)) for v in values]
        columns[field.name] = pa.array(values, type=field.type)
    return pa.table(columns, schema=schema)


def trial_balance_totals(table: pa.Table) -> tuple[Decimal, Decimal]:
    debit = sum((v for v in table.column("debit").to_pylist() if v is not None), Decimal(0))
    credit = sum((v for v in table.column("credit").to_pylist() if v is not None), Decimal(0))
    return debit, credit
