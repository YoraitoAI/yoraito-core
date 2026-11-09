"""The normalized tables every Yoraito tool reads.

``general_ledger``
    The PRD's ``general_ledger`` table plus the dimensions and currency fields
    QuickBooks has (class, location, contact, transaction currency and rate).
    Amounts are in the company's home currency, so they always add up; the
    transaction's own currency and exchange rate are kept beside them.
``trial_balance``
    One row per account per as-of date, as the source reports it.
``master_data``
    Name lists (accounts, customers, vendors, employees, items, classes,
    locations, terms, payment methods, tax codes and rates, company info): key
    fields typed, the full source record kept as JSON.
``budget``
    One row per budget, account, period and dimension.
``report_cells``
    Any source report in long form: one row per report row and column, with
    the row's section path. Templates pivot it back into a layout.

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
        # Asset, Liability, Equity, Revenue or Expense, whatever the source calls it.
        pa.field("account_classification", pa.string()),
        pa.field("debit", AMOUNT, nullable=False),
        pa.field("credit", AMOUNT, nullable=False),
        pa.field("amount", AMOUNT, nullable=False),
        pa.field("currency", pa.string(), nullable=False),
        pa.field("transaction_currency", pa.string()),
        pa.field("exchange_rate", pa.decimal128(18, 8)),
        pa.field("entity_name", pa.string(), nullable=False),
        pa.field("contact_type", pa.string()),
        pa.field("contact_id", pa.string()),
        pa.field("contact_name", pa.string()),
        pa.field("class_id", pa.string()),
        pa.field("class_name", pa.string()),
        pa.field("location_id", pa.string()),
        pa.field("location_name", pa.string()),
        pa.field("memo", pa.string()),
        pa.field("is_adjustment", pa.bool_()),
        pa.field("is_deleted", pa.bool_(), nullable=False),
        pa.field("updated_at", pa.timestamp("us", tz="UTC")),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

MASTER_DATA = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("source_system", pa.string(), nullable=False),
        pa.field("entity_type", pa.string(), nullable=False),
        pa.field("entity_id", pa.string(), nullable=False),
        pa.field("name", pa.string()),
        pa.field("fully_qualified_name", pa.string()),
        pa.field("code", pa.string()),
        pa.field("active", pa.bool_()),
        pa.field("parent_id", pa.string()),
        pa.field("updated_at", pa.timestamp("us", tz="UTC")),
        pa.field("record_json", pa.string(), nullable=False),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

BUDGET = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("source_system", pa.string(), nullable=False),
        pa.field("budget_id", pa.string(), nullable=False),
        pa.field("budget_name", pa.string()),
        pa.field("budget_type", pa.string()),
        pa.field("entry_type", pa.string()),
        pa.field("active", pa.bool_()),
        pa.field("period_date", pa.date32(), nullable=False),
        pa.field("account_id", pa.string(), nullable=False),
        pa.field("account_name", pa.string()),
        pa.field("class_id", pa.string()),
        pa.field("location_id", pa.string()),
        pa.field("customer_id", pa.string()),
        pa.field("amount", AMOUNT, nullable=False),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

REPORT_CELLS = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("source_system", pa.string(), nullable=False),
        pa.field("report_name", pa.string(), nullable=False),
        pa.field("report_key", pa.string(), nullable=False),
        pa.field("start_date", pa.date32()),
        pa.field("end_date", pa.date32()),
        pa.field("basis", pa.string()),
        pa.field("currency", pa.string()),
        pa.field("row_index", pa.int32(), nullable=False),
        pa.field("row_kind", pa.string(), nullable=False),  # "data" or "summary"
        pa.field("row_group", pa.string()),
        pa.field("row_path", pa.string()),
        pa.field("row_label", pa.string()),
        pa.field("row_ref", pa.string()),
        pa.field("column_index", pa.int32(), nullable=False),
        pa.field("column_key", pa.string()),
        pa.field("column_title", pa.string()),
        pa.field("column_start", pa.date32()),  # period a column covers (monthly P&L etc.)
        pa.field("column_end", pa.date32()),
        pa.field("value_text", pa.string()),
        pa.field("value_amount", AMOUNT),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

DATASETS: dict[str, pa.Schema] = {
    "trial_balance": TRIAL_BALANCE,
    "general_ledger": GENERAL_LEDGER,
    "master_data": MASTER_DATA,
    "budget": BUDGET,
    "report_cells": REPORT_CELLS,
}


CLASSIFICATIONS = ("Asset", "Liability", "Equity", "Revenue", "Expense")


def conform(table: pa.Table, schema: pa.Schema) -> pa.Table:
    """Bring a stored table up to the current schema: columns added since it
    was written come back empty, so old snapshots stay readable."""
    if table.schema.equals(schema):
        return table
    columns = {}
    for field in schema:
        if field.name in table.column_names:
            columns[field.name] = table.column(field.name).cast(field.type)
        elif field.nullable:
            columns[field.name] = pa.nulls(table.num_rows, type=field.type)
        else:
            raise ValueError(f"stored table lacks required column {field.name}")
    return pa.table(columns, schema=schema)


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
