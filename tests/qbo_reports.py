"""QuickBooks report payloads for tests, in the shapes Intuit's report
reference shows: columns with ``MetaData`` (``ColKey``; ``StartDate`` and
``EndDate`` on period columns), sections with a ``Header`` whose first cell
carries the id, data rows with ``ColData``, summaries with a ``group``."""

from __future__ import annotations

from yoraito_core.connectors.quickbooks.reports import general_ledger_columns


def header(name: str, start: str, end: str, no_data: bool = False) -> dict:
    return {
        "ReportName": name,
        "StartPeriod": start,
        "EndPeriod": end,
        "Currency": "USD",
        "ReportBasis": "Accrual",
        "Option": [{"Name": "NoReportData", "Value": "true" if no_data else "false"}],
    }


def empty_report(name: str, start: str, end: str) -> dict:
    return {"Header": header(name, start, end, no_data=True), "Columns": {"Column": []}, "Rows": {}}


def cell(value) -> dict:
    if isinstance(value, tuple):
        return {"value": value[0], "id": value[1]}
    return {"value": value}


GL_COLUMNS = general_ledger_columns(multicurrency=False, class_tracking=True, location_tracking=True)

# October 2026: an invoice, a bill and an adjusting journal entry with two lines
# on the same account. Debits and credits are 3,475.00 each.
GL_OCTOBER = [
    ("84", "Accounts Receivable (A/R)", [
        {"tx_date": "2026-10-05", "txn_type": ("Invoice", "130"), "doc_num": "1001", "is_adj": "No",
         "cust_name": ("Acme", "58"), "memo": "October services", "account_name": ("Accounts Receivable (A/R)", "84"),
         "debt_amt": "1000.00"},
    ]),
    ("1", "Services", [
        {"tx_date": "2026-10-05", "txn_type": ("Invoice", "130"), "doc_num": "1001", "is_adj": "No",
         "cust_name": ("Acme", "58"), "account_name": ("Services", "1"), "klass_name": ("West", "5000000000000123"),
         "dept_name": ("Denver", "2"), "credit_amt": "1000.00"},
    ]),
    ("7", "Rent or Lease", [
        {"tx_date": "2026-10-01", "txn_type": ("Bill", "140"), "doc_num": "R-10", "is_adj": "No",
         "vend_name": ("Landlord LLC", "61"), "account_name": ("Rent or Lease", "7"), "debt_amt": "2,400.00"},
    ]),
    ("33", "Accounts Payable (A/P)", [
        {"tx_date": "2026-10-01", "txn_type": ("Bill", "140"), "doc_num": "R-10", "is_adj": "No",
         "vend_name": ("Landlord LLC", "61"), "account_name": ("Accounts Payable (A/P)", "33"),
         "credit_amt": "2400.00"},
    ]),
    ("13", "Meals and Entertainment", [
        {"tx_date": "2026-10-31", "txn_type": ("Journal Entry", "150"), "doc_num": "ADJ-1", "is_adj": "Yes",
         "memo": "Team lunch", "account_name": ("Travel:Meals and Entertainment", "13"), "debt_amt": "50.00"},
        {"tx_date": "2026-10-31", "txn_type": ("Journal Entry", "150"), "doc_num": "ADJ-1", "is_adj": "Yes",
         "memo": "Client dinner", "account_name": ("Travel:Meals and Entertainment", "13"), "debt_amt": "25.00"},
    ]),
    ("35", "Checking", [
        {"txn_type": "Beginning Balance", "account_name": "Checking"},
        {"tx_date": "2026-10-31", "txn_type": ("Journal Entry", "150"), "doc_num": "ADJ-1", "is_adj": "Yes",
         "account_name": ("Checking", "35"), "credit_amt": "75.00"},
    ]),
]


def gl_report(sections=GL_OCTOBER, columns=GL_COLUMNS, colkey: bool = True,
              start: str = "2026-10-01", end: str = "2026-10-31") -> dict:
    cols = []
    for c in columns:
        col = {"ColTitle": c, "ColType": "Money" if c.endswith("_amt") else "String"}
        if colkey:
            col["MetaData"] = [{"Name": "ColKey", "Value": c}]
        cols.append(col)
    rows = []
    for account_id, account_name, lines in sections:
        data = [{"type": "Data", "ColData": [cell(line.get(c, "")) for c in columns]} for line in lines]
        blank = [{"value": ""}] * (len(columns) - 1)
        rows.append({
            "type": "Section",
            "Header": {"ColData": [{"id": account_id, "value": account_name}] + blank},
            "Rows": {"Row": data},
            "Summary": {"ColData": [{"value": f"Total for {account_name}"}] + blank},
        })
    return {"Header": header("GeneralLedger", start, end), "Columns": {"Column": cols}, "Rows": {"Row": rows}}


def money_column(title: str, start: str | None = None, end: str | None = None, key: str | None = None) -> dict:
    meta = []
    if start:
        meta += [{"Name": "StartDate", "Value": start}, {"Name": "EndDate", "Value": end}]
    meta.append({"Name": "ColKey", "Value": key or title})
    return {"ColTitle": title, "ColType": "Money", "MetaData": meta}


def section(title: str, group: str, rows: list[list], total: list, ref: str = "") -> dict:
    head = {"value": title}
    if ref:
        head["id"] = ref
    return {
        "type": "Section",
        "group": group,
        "Header": {"ColData": [head] + [{"value": ""}] * (len(total) - 1)},
        "Rows": {"Row": [{"type": "Data", "ColData": [cell(v) for v in r]} for r in rows]},
        "Summary": {"ColData": [cell(v) for v in total]},
    }


def pnl_monthly() -> dict:
    return {
        "Header": header("ProfitAndLoss", "2026-09-01", "2026-10-31"),
        "Columns": {"Column": [
            {"ColTitle": "", "ColType": "Account", "MetaData": [{"Name": "ColKey", "Value": "account"}]},
            money_column("Sep 2026", "2026-09-01", "2026-09-30"),
            money_column("Oct 2026", "2026-10-01", "2026-10-31"),
            money_column("Total", key="total"),
        ]},
        "Rows": {"Row": [
            section("Income", "Income", [[("Services", "1"), "500.00", "1000.00", "1500.00"]],
                    ["Total Income", "500.00", "1000.00", "1500.00"]),
            section("Expenses", "Expenses", [
                [("Rent or Lease", "7"), "2400.00", "2400.00", "4800.00"],
                [("Travel:Meals and Entertainment", "13"), "", "75.00", "75.00"],
            ], ["Total Expenses", "2400.00", "2475.00", "4875.00"]),
            {"type": "Section", "group": "NetIncome",
             "Summary": {"ColData": [cell(v) for v in ["Net Income", "-1900.00", "-1475.00", "-3375.00"]]}},
        ]},
    }


def balance_sheet(liabilities_and_equity: str = "1000.00") -> dict:
    return {
        "Header": header("BalanceSheet", "2026-10-01", "2026-10-31"),
        "Columns": {"Column": [
            {"ColTitle": "", "ColType": "Account", "MetaData": [{"Name": "ColKey", "Value": "account"}]},
            money_column("Oct 2026", "2026-10-01", "2026-10-31"),
        ]},
        "Rows": {"Row": [
            section("ASSETS", "TotalAssets", [[("Checking", "35"), "1000.00"]], ["TOTAL ASSETS", "1000.00"]),
            section("LIABILITIES AND EQUITY", "TotalLiabilitiesAndEquity", [[("Owner's Equity", "61"), "1000.00"]],
                    ["TOTAL LIABILITIES AND EQUITY", liabilities_and_equity]),
        ]},
    }


# Intuit's Budget query sample (amounts are JSON numbers).
BUDGET_QUERY = {"QueryResponse": {"startPosition": 1, "totalCount": 1, "Budget": [{
    "StartDate": "2014-01-01", "BudgetEntryType": "Monthly", "EndDate": "2014-12-31", "Name": "Sandbox Budget",
    "SyncToken": "1", "BudgetType": "ProfitAndLoss", "domain": "QBO", "sparse": False, "Active": True,
    "BudgetDetail": [
        {"Amount": 0, "AccountRef": {"name": "Services", "value": "1"}, "BudgetDate": "2014-01-01"},
        {"Amount": 0, "AccountRef": {"name": "Services", "value": "1"}, "BudgetDate": "2014-02-01"},
        {"Amount": 71.0, "AccountRef": {"name": "Unapplied Cash Payment Income", "value": "87"},
         "BudgetDate": "2014-12-01"},
    ],
    "Id": "1",
    "MetaData": {"CreateTime": "2015-07-14T13:59:45-07:00", "LastUpdatedTime": "2015-07-14T13:59:59-07:00"},
}], "maxResults": 1}}
