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
``documents``
    One row per transaction header: invoices, bills, payments, credit notes, purchase orders,
    journals, bank transactions and the like, normalized across systems.
``budget``
    One row per budget, account, period and dimension.
``report_cells``
    Any source report in long form: one row per report row and column, with
    the row's section path. Templates pivot it back into a layout.

Multi-company consolidation (:mod:`yoraito_core.consolidation`) keeps its
setup under a group tenant (``group-<slug>``), in these datasets:

``consolidation_group``
    The group: name, reporting currency, fiscal year start, the chart in use;
    one row per member company (tenant).
``standard_chart``
    The standard chart the members are mapped to: code, name, classification,
    section, role, keywords.
``coa_mapping``
    One rule per member account: the standard code it maps to, ``suggested``
    or ``confirmed``, confidence and reason, who confirmed it and when.
``fx_rates``
    Exchange rates the user entered: closing rates at a date, average rates
    for a period.
``eliminations``
    Manual elimination entries, one row per line, in the reporting currency.
``consolidation_detail``
    What each consolidated trial balance line is made of: every member account
    (local amount, rate, translated amount), elimination line and CTA amount.

The consolidated trial balance and reports go into the group tenant's own
``trial_balance`` and ``report_cells``, with ``source_system`` "consolidation".

Every row carries ``source_ref``: where the value came from in the source
system (report and row, or entity and id), or ``user:<name>`` for what a
person entered. Lineage and evidence build on it.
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
        pa.field("department_id", pa.string()),
        pa.field("department_name", pa.string()),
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

DOCUMENTS = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("source_system", pa.string(), nullable=False),
        pa.field("document_id", pa.string(), nullable=False),
        # Normalized type: Invoice, Bill, Credit Note, Bill Credit, Payment, Receipt, Refund,
        # Journal, Purchase Order, Sales Order, Bank Transaction, Deposit, Transfer, Expense, Other.
        pa.field("document_type", pa.string(), nullable=False),
        # The source system's own name for the type (SalesReceipt, ACCREC, CustInvc, ...).
        pa.field("source_type", pa.string()),
        pa.field("document_number", pa.string()),
        pa.field("document_date", pa.date32(), nullable=False),
        pa.field("due_date", pa.date32()),
        pa.field("contact_id", pa.string()),
        pa.field("contact_name", pa.string()),
        pa.field("contact_type", pa.string()),
        pa.field("status", pa.string()),
        pa.field("currency", pa.string()),
        pa.field("exchange_rate", pa.decimal128(18, 8)),
        pa.field("total", AMOUNT, nullable=False),
        pa.field("amount_paid", AMOUNT),
        pa.field("amount_due", AMOUNT),
        pa.field("reference", pa.string()),
        pa.field("memo", pa.string()),
        pa.field("created_at", pa.timestamp("us", tz="UTC")),
        pa.field("updated_at", pa.timestamp("us", tz="UTC")),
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

RATE = pa.decimal128(18, 10)
TIMESTAMP = pa.timestamp("us", tz="UTC")

CONSOLIDATION_GROUP = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),  # the group tenant, group-<slug>
        pa.field("name", pa.string(), nullable=False),
        pa.field("reporting_currency", pa.string(), nullable=False),
        pa.field("fiscal_year_start_month", pa.int32(), nullable=False),
        pa.field("chart_name", pa.string(), nullable=False),
        pa.field("member_index", pa.int32(), nullable=False),
        pa.field("member_tenant_id", pa.string(), nullable=False),
        pa.field("member_name", pa.string()),
        pa.field("created_by", pa.string()),
        pa.field("created_at", TIMESTAMP),
        pa.field("updated_by", pa.string()),
        pa.field("updated_at", TIMESTAMP),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

STANDARD_CHART = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("chart_name", pa.string(), nullable=False),
        pa.field("code", pa.string(), nullable=False),
        pa.field("name", pa.string(), nullable=False),
        pa.field("classification", pa.string(), nullable=False),
        pa.field("section", pa.string(), nullable=False),
        pa.field("role", pa.string()),  # cta, retained_earnings, section_default
        pa.field("keywords", pa.list_(pa.string())),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

COA_MAPPING = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("member_tenant_id", pa.string(), nullable=False),
        pa.field("source_system", pa.string(), nullable=False),
        pa.field("account_id", pa.string(), nullable=False),
        pa.field("account_code", pa.string()),
        pa.field("account_name", pa.string()),
        pa.field("account_type", pa.string()),
        pa.field("account_classification", pa.string()),
        pa.field("standard_code", pa.string(), nullable=False),
        pa.field("status", pa.string(), nullable=False),  # suggested or confirmed
        pa.field("confidence", pa.float64()),
        pa.field("reason", pa.string()),
        pa.field("cross_class_override", pa.bool_(), nullable=False),
        pa.field("created_at", TIMESTAMP),
        pa.field("confirmed_by", pa.string()),
        pa.field("confirmed_at", TIMESTAMP),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

FX_RATES = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("from_currency", pa.string(), nullable=False),
        pa.field("to_currency", pa.string(), nullable=False),
        pa.field("rate_type", pa.string(), nullable=False),  # closing or average
        pa.field("start_date", pa.date32()),  # average rates: first day of the period
        pa.field("end_date", pa.date32(), nullable=False),  # closing date, or last day of the period
        pa.field("rate", RATE, nullable=False),  # 1 from_currency = rate to_currency
        pa.field("note", pa.string()),
        pa.field("entered_by", pa.string()),
        pa.field("entered_at", TIMESTAMP),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

ELIMINATIONS = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("entry_id", pa.string(), nullable=False),
        pa.field("entry_date", pa.date32(), nullable=False),
        pa.field("description", pa.string(), nullable=False),
        pa.field("line_number", pa.int32(), nullable=False),
        pa.field("standard_code", pa.string(), nullable=False),
        pa.field("debit", AMOUNT, nullable=False),
        pa.field("credit", AMOUNT, nullable=False),
        pa.field("currency", pa.string(), nullable=False),
        pa.field("memo", pa.string()),
        pa.field("created_by", pa.string()),
        pa.field("created_at", TIMESTAMP),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

CONSOLIDATION_DETAIL = pa.schema(
    [
        pa.field("tenant_id", pa.string(), nullable=False),
        pa.field("as_of", pa.date32(), nullable=False),
        pa.field("standard_code", pa.string(), nullable=False),
        pa.field("standard_name", pa.string(), nullable=False),
        pa.field("contributor", pa.string(), nullable=False),  # member, elimination or cta
        pa.field("member_tenant_id", pa.string()),
        pa.field("source_system", pa.string()),
        pa.field("account_id", pa.string()),
        pa.field("account_code", pa.string()),
        pa.field("account_name", pa.string()),
        pa.field("local_amount", AMOUNT, nullable=False),  # debit-positive, in local_currency
        pa.field("local_currency", pa.string(), nullable=False),
        pa.field("rate_type", pa.string(), nullable=False),  # closing, average, same_currency, reporting, cta
        pa.field("rate", RATE, nullable=False),
        pa.field("amount", AMOUNT, nullable=False),  # debit-positive, in currency (the reporting currency)
        pa.field("currency", pa.string(), nullable=False),
        pa.field("source_ref", pa.string(), nullable=False),
    ]
)

DATASETS: dict[str, pa.Schema] = {
    "trial_balance": TRIAL_BALANCE,
    "general_ledger": GENERAL_LEDGER,
    "master_data": MASTER_DATA,
    "documents": DOCUMENTS,
    "budget": BUDGET,
    "report_cells": REPORT_CELLS,
    "consolidation_group": CONSOLIDATION_GROUP,
    "standard_chart": STANDARD_CHART,
    "coa_mapping": COA_MAPPING,
    "fx_rates": FX_RATES,
    "eliminations": ELIMINATIONS,
    "consolidation_detail": CONSOLIDATION_DETAIL,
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
