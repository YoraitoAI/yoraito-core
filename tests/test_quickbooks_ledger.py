import copy
from datetime import date
from decimal import Decimal

import pytest

from conftest import load
from qbo_reports import (
    BUDGET_QUERY,
    GL_COLUMNS,
    GL_OCTOBER,
    balance_sheet,
    gl_report,
    pnl_monthly,
)
from yoraito_core.connectors.quickbooks.masterdata import budget_rows, master_data_rows, month_number
from yoraito_core.connectors.quickbooks.reports import (
    ReportError,
    check_balance_sheet,
    general_ledger_columns,
    general_ledger_rows,
    report_cell_rows,
)
from yoraito_core.ledger import to_table
from yoraito_core.money import parse_json_amount


def accounts():
    return {a["Id"]: a for a in load("qbo_accounts.json")["QueryResponse"]["Account"]}


# -- general ledger -------------------------------------------------------------------


def test_general_ledger_lines():
    rows = general_ledger_rows(gl_report(), "qbo-1", "Cobalt Ridge", accounts(), GL_COLUMNS)
    assert len(rows) == 7  # the beginning-balance row is not a posting
    by_txn = {}
    for r in rows:
        by_txn.setdefault(r["transaction_id"], []).append(r)
    assert set(by_txn) == {"130", "140", "150"}
    for lines in by_txn.values():
        assert sum(r["debit"] for r in lines) == sum(r["credit"] for r in lines)

    services = next(r for r in rows if r["account_id"] == "1")
    assert services["transaction_type"] == "Invoice"
    assert services["account_code"] == "4000" and services["account_type"] == "Income"
    assert services["account_classification"] == "Revenue"
    assert services["credit"] == Decimal("1000.00") and services["amount"] == Decimal("-1000.00")
    assert (services["contact_type"], services["contact_id"], services["contact_name"]) == ("Customer", "58", "Acme")
    assert (services["class_id"], services["class_name"]) == ("5000000000000123", "West")
    assert (services["location_id"], services["location_name"]) == ("2", "Denver")
    assert services["entity_name"] == "Cobalt Ridge"
    assert services["currency"] == services["transaction_currency"] == "USD"

    rent = next(r for r in rows if r["account_id"] == "7")
    assert rent["debit"] == Decimal("2400.00")  # thousands separator in the report text
    assert rent["contact_type"] == "Vendor"

    meals = [r for r in rows if r["account_id"] == "13"]
    assert [r["line_item_id"] for r in meals] == ["13:0", "13:1"]
    assert [r["memo"] for r in meals] == ["Team lunch", "Client dinner"]
    assert all(r["is_adjustment"] is True for r in meals)
    assert meals[0]["account_name"] == "Travel:Meals and Entertainment"
    assert meals[0]["source_ref"].startswith("qbo:reports/GeneralLedger?start_date=2026-10-01&end_date=2026-10-31#row=")
    to_table("general_ledger", rows)  # every required column is filled


def test_general_ledger_without_column_keys_uses_requested_order():
    rows = general_ledger_rows(gl_report(colkey=False), "qbo-1", "Co", accounts(), GL_COLUMNS)
    assert len(rows) == 7


def test_general_ledger_account_from_section_header():
    sections = copy.deepcopy(GL_OCTOBER)
    for _, _, lines in sections:
        for line in lines:
            if isinstance(line.get("account_name"), tuple):
                line["account_name"] = line["account_name"][0]  # no id on the cell
    rows = general_ledger_rows(gl_report(sections), "qbo-1", "Co", accounts(), GL_COLUMNS)
    assert {r["account_id"] for r in rows} == {"84", "1", "7", "33", "13", "35"}


def test_general_ledger_must_balance():
    sections = copy.deepcopy(GL_OCTOBER)
    sections[0][2][0]["debt_amt"] = "1000.01"
    with pytest.raises(ReportError, match="does not balance"):
        general_ledger_rows(gl_report(sections), "qbo-1", "Co", accounts(), GL_COLUMNS)


def test_general_ledger_amount_without_transaction_is_an_error():
    sections = copy.deepcopy(GL_OCTOBER)
    sections[0][2][0]["txn_type"] = "Invoice"  # lost its id
    with pytest.raises(ReportError, match="no transaction id"):
        general_ledger_rows(gl_report(sections), "qbo-1", "Co", accounts(), GL_COLUMNS)


def test_general_ledger_multicurrency_columns():
    columns = general_ledger_columns(multicurrency=True, class_tracking=False, location_tracking=False)
    assert columns[-4:] == ["debt_home_amt", "credit_home_amt", "currency", "exch_rate"]
    assert "klass_name" not in columns and "dept_name" not in columns
    sections = [
        ("84", "Accounts Receivable (A/R)", [{"tx_date": "2026-10-05", "txn_type": ("Invoice", "130"),
                                              "account_name": ("Accounts Receivable (A/R)", "84"),
                                              "debt_home_amt": "1100.00", "currency": "EUR", "exch_rate": "1.1"}]),
        ("1", "Services", [{"tx_date": "2026-10-05", "txn_type": ("Invoice", "130"), "account_name": ("Services", "1"),
                            "credit_home_amt": "1100.00", "currency": "EUR", "exch_rate": "1.1"}]),
    ]
    report = gl_report(sections, columns)
    rows = general_ledger_rows(report, "qbo-1", "Co", accounts(), columns)
    assert rows[0]["debit"] == Decimal("1100.00")
    assert (rows[0]["currency"], rows[0]["transaction_currency"], rows[0]["exchange_rate"]) == ("USD", "EUR", Decimal("1.1"))


def test_general_ledger_no_data():
    report = gl_report()
    report["Header"]["Option"] = [{"Name": "NoReportData", "Value": "true"}]
    assert general_ledger_rows(report, "qbo-1", "Co", accounts(), GL_COLUMNS) == []


# -- reports in long form -------------------------------------------------------------


def test_monthly_pnl_cells():
    rows = report_cell_rows(pnl_monthly(), "qbo-1", "pnl-key", "Accrual")
    services_oct = next(r for r in rows if r["row_ref"] == "1" and r["column_title"] == "Oct 2026")
    assert services_oct["value_amount"] == Decimal("1000.00")
    assert (services_oct["column_start"], services_oct["column_end"]) == (date(2026, 10, 1), date(2026, 10, 31))
    assert services_oct["row_path"] == "Income" and services_oct["row_kind"] == "data"
    meals_sep = next(r for r in rows if r["row_ref"] == "13" and r["column_title"] == "Sep 2026")
    assert meals_sep["value_amount"] is None  # blank stays blank
    net = [r for r in rows if r["row_group"] == "NetIncome"]
    assert [r["value_amount"] for r in net] == [Decimal("-1900.00"), Decimal("-1475.00"), Decimal("-3375.00")]
    assert next(r for r in net if r["column_key"] == "total")["column_start"] is None
    to_table("report_cells", rows)


def test_balance_sheet_check():
    check_balance_sheet(balance_sheet())
    with pytest.raises(ReportError, match="total assets"):
        check_balance_sheet(balance_sheet(liabilities_and_equity="999.00"))


# -- master data and budgets ----------------------------------------------------------


@pytest.mark.parametrize("value, expected", [("January", 1), ("april", 4), ("10", 10), (None, 1), ("Smarch", 1)])
def test_month_number(value, expected):
    assert month_number(value) == expected


def test_master_data_rows():
    records = load("qbo_accounts.json")["QueryResponse"]["Account"]
    rows = master_data_rows("Account", records, "qbo-1")
    checking = rows[0]
    assert (checking["entity_type"], checking["entity_id"], checking["name"], checking["code"]) == (
        "Account", "35", "Checking", "1000")
    inactive = next(r for r in rows if r["entity_id"] == "90")
    assert inactive["active"] is False
    customer = master_data_rows("Customer", [{"Id": "58", "DisplayName": "Acme", "Active": True,
                                              "MetaData": {"LastUpdatedTime": "2026-10-05T10:00:00-07:00"}}], "qbo-1")[0]
    assert customer["name"] == "Acme"
    assert customer["updated_at"].isoformat() == "2026-10-05T17:00:00+00:00"
    to_table("master_data", rows)


def test_budget_rows_from_intuit_sample():
    rows = budget_rows(BUDGET_QUERY["QueryResponse"]["Budget"], "qbo-1")
    assert len(rows) == 3
    assert rows[2]["amount"] == Decimal("71.0000")
    assert (rows[2]["period_date"], rows[2]["account_id"], rows[2]["entry_type"]) == (date(2014, 12, 1), "87", "Monthly")
    to_table("budget", rows)


def test_parse_json_amount():
    assert parse_json_amount(71.0) == Decimal("71.0000")
    assert parse_json_amount(0.1) == Decimal("0.1000")
    assert parse_json_amount(1234567.89) == Decimal("1234567.8900")
    assert parse_json_amount("12.50") == Decimal("12.5000")
    with pytest.raises(ValueError):
        parse_json_amount(float("nan"))
