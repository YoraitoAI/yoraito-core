"""NetSuite data into the normalized tables.

The general ledger comes from SuiteQL: ``TransactionAccountingLine`` (the GL
impact of every transaction line, in the base currency of the line's
subsidiary) joined to ``TransactionLine`` (subsidiary, class, location,
entity, memo), ``Transaction`` (date, number, type, currency, rate) and
``Account`` (type). The join follows Oracle's own SuiteQL sample
(section_158039627694.html, checked 11 Nov 2026):
``transactionLine.transaction = TransactionAccountingLine.transaction AND
transactionLine.id = TransactionAccountingLine.transactionline``.

The trial balance, P&L by month and balance sheet by month are computed from
that ledger, as for Zoho. NetSuite's financial reports are not available over
REST web services or SuiteQL (they are UI and SuiteScript reports), and
summing ``TransactionAccountingLine`` is exactly what a period balance is.
Earlier fiscal years' profit appears as retained earnings, because NetSuite
does not post closing entries either.

Account types: Oracle's "Account Types" page (section_3947502870.html) lists
the types and whether each is an asset, liability, equity, income or expense
account. The internal ids used in SuiteQL (``accttype``) are not published as
a list: ``OthCurrAsset`` appears in the REST Account sample
(section_0902085857.html), ``AcctPay``, ``AcctRec``, ``COGS``, ``DeferExpense``,
``DeferRevenue`` and ``UnbilledRec`` on the system-generated accounts page
(bridgehead_4078513386.html); the others (``Bank``, ``FixedAsset``,
``OthAsset``, ``CredCard``, ``OthCurrLiab``, ``LongTermLiab``, ``Equity``,
``Income``, ``OthIncome``, ``Expense``, ``OthExpense``, ``Stat``,
``NonPosting``) follow the same naming and are widely used, but unconfirmed.
Unknown ids fall back to the words in them.

Amounts are Decimal throughout.
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from collections.abc import Iterable
from datetime import date
from decimal import Decimal, InvalidOperation

from ...money import parse_json_amount
from ..zoho.reports import AGING_BUCKETS, fiscal_year_start, month_end, month_starts

ZERO = Decimal(0)
SOURCE = "netsuite"

# accttype (lower-cased) -> (classification, statement section)
ACCOUNT_TYPES: dict[str, tuple[str, tuple[str, ...]]] = {
    "bank": ("Asset", ("Assets", "Current Assets")),
    "acctrec": ("Asset", ("Assets", "Current Assets")),
    "unbilledrec": ("Asset", ("Assets", "Current Assets")),
    "othcurrasset": ("Asset", ("Assets", "Current Assets")),
    "deferexpense": ("Asset", ("Assets", "Current Assets")),
    "fixedasset": ("Asset", ("Assets", "Fixed Assets")),
    "othasset": ("Asset", ("Assets", "Other Assets")),
    "acctpay": ("Liability", ("Liabilities and Equity", "Liabilities", "Current Liabilities")),
    "credcard": ("Liability", ("Liabilities and Equity", "Liabilities", "Current Liabilities")),
    "othcurrliab": ("Liability", ("Liabilities and Equity", "Liabilities", "Current Liabilities")),
    "deferrevenue": ("Liability", ("Liabilities and Equity", "Liabilities", "Current Liabilities")),
    "longtermliab": ("Liability", ("Liabilities and Equity", "Liabilities", "Long Term Liabilities")),
    "equity": ("Equity", ("Liabilities and Equity", "Equity")),
    "income": ("Revenue", ("Income",)),
    "othincome": ("Revenue", ("Other Income",)),
    "cogs": ("Expense", ("Cost of Goods Sold",)),
    "expense": ("Expense", ("Expenses",)),
    "othexpense": ("Expense", ("Other Expenses",)),
}
# Not money: statistical accounts hold units, non-posting accounts hold orders.
NON_MONETARY = ("stat", "nonposting")
_WORDS = (("receivable", "Asset"), ("rec", "Asset"), ("asset", "Asset"), ("liab", "Liability"),
          ("payable", "Liability"), ("pay", "Liability"), ("equity", "Equity"), ("income", "Revenue"),
          ("revenue", "Revenue"), ("expense", "Expense"), ("cogs", "Expense"), ("cost", "Expense"))
_FALLBACK_SECTION = {"Asset": ("Assets", "Other Assets"),
                     "Liability": ("Liabilities and Equity", "Liabilities", "Current Liabilities"),
                     "Equity": ("Liabilities and Equity", "Equity"), "Revenue": ("Income",),
                     "Expense": ("Expenses",)}


def classification(account_type: str | None) -> str | None:
    kind = (account_type or "").strip().lower()
    if kind in ACCOUNT_TYPES:
        return ACCOUNT_TYPES[kind][0]
    if kind in NON_MONETARY:
        return None
    for word, cls in _WORDS:
        if word in kind:
            return cls
    return None


def section(account_type: str | None) -> tuple[str, ...] | None:
    kind = (account_type or "").strip().lower()
    if kind in ACCOUNT_TYPES:
        return ACCOUNT_TYPES[kind][1]
    cls = classification(kind)
    return _FALLBACK_SECTION.get(cls) if cls else None


def flag(value) -> bool | None:
    """NetSuite booleans arrive as ``'T'``/``'F'`` (or JSON booleans)."""
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return None
    return str(value).upper() in ("T", "TRUE", "Y", "YES", "1")


def amount(value) -> Decimal:
    if value is None or value == "":
        return ZERO
    return parse_json_amount(value)


def iso_date(value) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _rate(value) -> Decimal | None:
    """An exchange rate, kept to 8 places (amounts get 4)."""
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        rate = Decimal(repr(value) if isinstance(value, float) else str(value).strip())
    except InvalidOperation:
        return None
    return rate.quantize(Decimal("0.00000001")) if rate.is_finite() else None


def account_name(account: dict, account_id: str) -> str:
    return (account.get("acctname") or account.get("accountsearchdisplaynamecopy") or account.get("fullname")
            or account.get("accountsearchdisplayname") or account_id)


def budget_rows(records: list[dict], tenant_id: str) -> list[dict]:
    """One row per NetSuite budget line, ready for the ``budget`` table.

    NetSuite keeps one ``Budgets`` header per account, fiscal year, category and
    combination of dimensions (subsidiary, class, department, location,
    customer), and the monthly amounts in ``BudgetsMachine``. One header is
    therefore not one budget; the ``budget_id`` here groups the headers that
    share a year, category and dimensions, so the budget covers every account.
    """
    rows = []
    for record in records:
        period = iso_date(record.get("period_start"))
        year_id = str(record.get("year_id") or "").strip()
        account_id = str(record.get("account_id") or "").strip()
        if period is None or not year_id or not account_id:
            continue
        dimensions = [str(record.get(key) or "").strip()
                      for key in ("subsidiary_id", "class_id", "department_id", "location_id", "customer_id")]
        group = f"netsuite-{year_id}-{str(record.get('category_id') or 'budget').strip()}"
        if any(dimensions):
            group += "-" + "-".join(dimension or "0" for dimension in dimensions)
        name = " ".join(str(value) for value in (record.get("year_name"), record.get("category_name")) if value)
        header_id = str(record.get("header_id") or "").strip()
        rows.append({
            "tenant_id": tenant_id,
            "source_system": SOURCE,
            "budget_id": group,
            "budget_name": name or year_id,
            "budget_type": record.get("category_name") or "Budget",
            "entry_type": "Monthly",
            "active": True,
            "period_date": period,
            "account_id": account_id,
            "account_name": record.get("account_name"),
            "class_id": str(record.get("class_id") or "") or None,
            "location_id": str(record.get("location_id") or "") or None,
            "customer_id": str(record.get("customer_id") or "") or None,
            "amount": amount(record.get("amount")),
            "source_ref": f"netsuite:budget/{header_id}#period={record.get('period_id')}",
        })
    return rows


# -- general ledger -------------------------------------------------------------------------

CUSTOMER_TYPES = {"CustInvc", "CustPymt", "CustCred", "CashSale", "CashRfnd", "CustDep", "CustRfnd", "RtnAuth"}
VENDOR_TYPES = {"VendBill", "VendPymt", "VendCred", "VPrep", "VPrepApp", "PurchOrd"}
EMPLOYEE_TYPES = {"ExpRept", "Paycheck"}


def contact_type(tran_type: str | None) -> str | None:
    if tran_type in CUSTOMER_TYPES:
        return "Customer"
    if tran_type in VENDOR_TYPES:
        return "Vendor"
    if tran_type in EMPLOYEE_TYPES:
        return "Employee"
    return None


def ledger_rows(items: Iterable[dict], accounts: dict[str, dict], periods: dict[str, dict],
                currencies: dict[str, str], tenant_id: str, company_name: str, currency: str) -> list[dict]:
    """General ledger rows from the ledger query (see ``connector.LEDGER_SELECT``).

    Debits and credits are ``TransactionAccountingLine.debit``/``credit``, in
    the base currency of the line's subsidiary.
    """
    rows = []
    for item in items:
        day = iso_date(item.get("trandate"))
        tran_id = str(item.get("tran_id") or "")
        line_id = str(item.get("line_id") or "")
        account_id = str(item.get("account") or "")
        if day is None or not tran_id or not account_id:
            continue
        account = accounts.get(account_id) or {}
        account_type = str(account.get("accttype") or "")
        debit, credit = amount(item.get("debit")), amount(item.get("credit"))
        if debit < 0 or credit < 0:  # a negative debit is a credit, and the other way round
            net = debit - credit
            debit, credit = (net, ZERO) if net > 0 else (ZERO, -net)
        period = periods.get(str(item.get("period") or "")) or {}
        tran_type = str(item.get("tran_type") or "")
        entity_id = item.get("line_entity") or item.get("tran_entity")
        entity_name = item.get("line_entity_name") if item.get("line_entity") else item.get("tran_entity_name")
        record = str(item.get("record_type") or "transaction")
        rows.append({
            "tenant_id": tenant_id, "source_system": SOURCE, "transaction_id": tran_id,
            "transaction_type": item.get("tran_type_name") or tran_type or "unknown",
            "line_item_id": f"{tran_id}:{line_id}", "transaction_date": day, "posting_date": None,
            "doc_number": item.get("tranid") or None,
            "account_id": account_id, "account_code": account.get("acctnumber") or None,
            "account_name": account_name(account, account_id), "account_type": account_type,
            "account_sub_type": account.get("sspecacct") or None,
            "account_classification": classification(account_type),
            "debit": debit, "credit": credit, "amount": debit - credit,
            "currency": currency, "transaction_currency": currencies.get(str(item.get("currency") or "")) or currency,
            "exchange_rate": _rate(item.get("exchangerate")), "entity_name": company_name,
            "contact_type": contact_type(tran_type) if entity_id else None,
            "contact_id": str(entity_id) if entity_id else None, "contact_name": entity_name or None,
            "class_id": str(item["class_id"]) if item.get("class_id") else None,
            "class_name": item.get("class_name") or None,
            "location_id": str(item["location_id"]) if item.get("location_id") else None,
            "location_name": item.get("location_name") or None,
            "department_id": str(item["department_id"]) if item.get("department_id") else None,
            "department_name": item.get("department_name") or None,
            "memo": item.get("line_memo") or item.get("tran_memo") or None,
            "is_adjustment": flag(period.get("isadjust")) if period else None,
            "is_deleted": False, "updated_at": None,
            "source_ref": f"netsuite:{record}/{tran_id}#line={line_id}&account={account_id}",
        })
    return rows


def outside_period(items: Iterable[dict], periods: dict[str, dict]) -> dict[str, int]:
    """Lines whose transaction date falls outside their posting period, by month."""
    out: dict[str, int] = defaultdict(int)
    for item in items:
        period = periods.get(str(item.get("period") or ""))
        day = iso_date(item.get("trandate"))
        start, end = (iso_date(period.get("startdate")), iso_date(period.get("enddate"))) if period else (None, None)
        if day and start and end and not start <= day <= end:
            out[f"{day:%Y-%m}"] += 1
    return dict(out)


# -- balances --------------------------------------------------------------------------------

Posting = tuple[str, date, Decimal]  # (account id, transaction date, debit - credit)


def _cls(accounts: dict, account_id: str) -> str | None:
    return classification((accounts.get(account_id) or {}).get("accttype"))


def _profit(postings: Iterable[Posting], accounts: dict, start: date | None, end: date) -> Decimal:
    """Credit-positive profit of postings in ``start``..``end``."""
    total = ZERO
    for account_id, day, net in postings:
        if _cls(accounts, account_id) in ("Revenue", "Expense") and (start is None or day >= start) and day <= end:
            total -= net
    return total


def balances(postings: list[Posting], accounts: dict, as_of: date, fiscal_start: date) -> dict[str, Decimal]:
    """Debit-positive balance per account as of ``as_of``: balance-sheet accounts
    cumulative, income and expense accounts from ``fiscal_start``."""
    out: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for account_id, day, net in postings:
        if day > as_of:
            continue
        if _cls(accounts, account_id) in ("Revenue", "Expense") and day < fiscal_start:
            continue
        out[account_id] += net
    return out


RETAINED_ID = "retained-earnings"
RETAINED_NAME = "Retained Earnings (earlier years' profit)"


def _sort_key(accounts: dict):
    return lambda account_id: ((accounts.get(account_id) or {}).get("acctnumber") or "",
                               account_name(accounts.get(account_id) or {}, account_id).lower())


def trial_balance_rows(postings: list[Posting], accounts: dict, tenant_id: str, as_of: date,
                       fiscal_start_month: int, currency: str) -> list[dict]:
    fy_start = fiscal_year_start(as_of, fiscal_start_month)
    bal = balances(postings, accounts, as_of, fy_start)
    retained = _profit(postings, accounts, None, date.fromordinal(fy_start.toordinal() - 1))
    entries = [(a, bal[a]) for a in sorted(bal, key=_sort_key(accounts))]
    if retained:
        entries.append((RETAINED_ID, -retained))
    rows = []
    for account_id, net in entries:
        if net == 0:
            continue
        account = accounts.get(account_id) or {}
        account_type = "Equity" if account_id == RETAINED_ID else str(account.get("accttype") or "")
        rows.append({
            "tenant_id": tenant_id, "source_system": SOURCE, "as_of": as_of, "account_id": account_id,
            "account_code": account.get("acctnumber") or None,
            "account_name": RETAINED_NAME if account_id == RETAINED_ID else account_name(account, account_id),
            "account_type": account_type, "classification": classification(account_type),
            "debit": net if net > 0 else ZERO, "credit": -net if net < 0 else ZERO, "currency": currency,
            "source_ref": f"netsuite:computed/trial_balance?as_of={as_of.isoformat()}#{account_id}",
        })
    return rows


# -- P&L and balance sheet by month ------------------------------------------------------------


class _Cells:
    """Builds ``report_cells`` rows for one report."""

    def __init__(self, tenant_id: str, report_name: str, report_key: str, columns: list[tuple],
                 start: date | None, end: date, basis: str | None, currency: str) -> None:
        self.args = (tenant_id, report_name, report_key, start, end, basis, currency)
        self.columns = columns
        self.rows: list[dict] = []
        self.index = 0

    def add(self, kind: str, group: str | None, path: tuple[str, ...], label: str, ref: str | None,
            values: list, texts: list[str] | None = None) -> None:
        tenant_id, report_name, report_key, start, end, basis, currency = self.args
        self.index += 1
        texts = texts or []
        for i, ((title, col_start, col_end), value) in enumerate(zip(self.columns, values), start=1):
            text = texts[i - 1] if i <= len(texts) else None if value is None else f"{value:.2f}"
            self.rows.append({
                "tenant_id": tenant_id, "source_system": SOURCE, "report_name": report_name,
                "report_key": report_key, "start_date": start, "end_date": end, "basis": basis,
                "currency": currency, "row_index": self.index, "row_kind": kind, "row_group": group,
                "row_path": " > ".join(path) or None, "row_label": label, "row_ref": ref,
                "column_index": i, "column_key": title, "column_title": title,
                "column_start": col_start, "column_end": col_end,
                "value_text": text, "value_amount": value,
                "source_ref": f"netsuite:computed/{report_name}?key={report_key}#row={self.index}&col={i}",
            })


PNL_SECTIONS = (("Income", 1), ("Cost of Goods Sold", -1), ("Expenses", -1), ("Other Income", 1),
                ("Other Expenses", -1))  # sign: +1 shown credit-positive, -1 debit-positive


def profit_and_loss_cells(postings: list[Posting], accounts: dict, tenant_id: str, report_key: str,
                          start: date, end: date, basis: str, currency: str) -> list[dict]:
    """P&L by month with a Total column."""
    months = month_starts(start, end)
    columns = [(f"{m:%b %Y}", m, month_end(m)) for m in months] + [("Total", months[0], month_end(months[-1]))]
    per: dict[str, list[Decimal]] = defaultdict(lambda: [ZERO] * len(months))
    for account_id, day, net in postings:
        if _cls(accounts, account_id) not in ("Revenue", "Expense") or not months[0] <= day <= end:
            continue
        per[account_id][(day.year - months[0].year) * 12 + day.month - months[0].month] += net
    cells = _Cells(tenant_id, "ProfitAndLoss", report_key, columns, months[0], month_end(months[-1]), basis, currency)
    totals: dict[str, list[Decimal]] = {}
    for title, sign in PNL_SECTIONS:
        ids = sorted((a for a in per if section((accounts.get(a) or {}).get("accttype")) == (title,)),
                     key=_sort_key(accounts))
        part = [ZERO] * len(months)
        for account_id in ids:
            values = [-v if sign > 0 else v for v in per[account_id]]
            part = [s + v for s, v in zip(part, values)]
            cells.add("data", None, (title,), account_name(accounts.get(account_id) or {}, account_id), account_id,
                      [v or None for v in values] + [sum(values, ZERO)])
        totals[title] = part
        if ids:
            cells.add("summary", title.replace(" ", ""), (title,), f"Total {title}", None, part + [sum(part, ZERO)])
        if title == "Cost of Goods Sold":
            gross = [i - c for i, c in zip(totals["Income"], part)]
            cells.add("summary", "GrossProfit", (), "Gross Profit", None, gross + [sum(gross, ZERO)])
        if title == "Expenses":
            operating = [g - e for g, e in zip(gross, part)]
            cells.add("summary", "NetOperatingIncome", (), "Net Operating Income", None,
                      operating + [sum(operating, ZERO)])
    other = [i - e for i, e in zip(totals["Other Income"], totals["Other Expenses"])]
    if any(other):
        cells.add("summary", "NetOtherIncome", (), "Net Other Income", None, other + [sum(other, ZERO)])
    net = [o + x for o, x in zip(operating, other)]
    cells.add("summary", "NetIncome", (), "Net Income", None, net + [sum(net, ZERO)])
    return cells.rows


def balance_sheet_cells(postings: list[Posting], accounts: dict, tenant_id: str, report_key: str, start: date,
                        end: date, fiscal_start_month: int, basis: str, currency: str) -> list[dict]:
    """Balance sheet at each month end."""
    months = month_starts(start, end)
    columns = [(f"{m:%b %Y}", m, month_end(m)) for m in months]
    by_col: list[dict[str, Decimal]] = []
    retained, net_income = [], []
    for m in months:
        as_of = min(month_end(m), end)
        fy_start = fiscal_year_start(as_of, fiscal_start_month)
        bal = balances(postings, accounts, as_of, fy_start)
        by_col.append({a: v for a, v in bal.items()
                       if (section((accounts.get(a) or {}).get("accttype")) or ("",))[0] in
                       ("Assets", "Liabilities and Equity")})
        retained.append(_profit(postings, accounts, None, date.fromordinal(fy_start.toordinal() - 1)))
        net_income.append(_profit(postings, accounts, fy_start, as_of))
    ids = {a for col in by_col for a in col}
    cells = _Cells(tenant_id, "BalanceSheet", report_key, columns, months[0], end, basis, currency)

    def rows(path: tuple[str, ...], sign: int) -> list[Decimal]:
        part = [ZERO] * len(months)
        for account_id in sorted((a for a in ids if section((accounts.get(a) or {}).get("accttype")) == path),
                                 key=_sort_key(accounts)):
            values = [sign * col.get(account_id, ZERO) for col in by_col]
            if any(values):
                part = [s + v for s, v in zip(part, values)]
                cells.add("data", None, path, account_name(accounts.get(account_id) or {}, account_id), account_id,
                          values)
        return part

    def total(path: tuple[str, ...], label: str, values: list[Decimal]) -> None:
        cells.add("summary", label.replace(" ", ""), path, label, None, values)

    assets = [ZERO] * len(months)
    for sub in ("Current Assets", "Fixed Assets", "Other Assets"):
        part = rows(("Assets", sub), 1)
        if any(part):
            total(("Assets", sub), f"Total {sub}", part)
        assets = [a + p for a, p in zip(assets, part)]
    total(("Assets",), "Total Assets", assets)
    liabilities = [ZERO] * len(months)
    for sub in ("Current Liabilities", "Long Term Liabilities"):
        part = rows(("Liabilities and Equity", "Liabilities", sub), -1)
        if any(part):
            total(("Liabilities and Equity", "Liabilities", sub), f"Total {sub}", part)
        liabilities = [a + p for a, p in zip(liabilities, part)]
    total(("Liabilities and Equity", "Liabilities"), "Total Liabilities", liabilities)
    equity = rows(("Liabilities and Equity", "Equity"), -1)
    cells.add("data", None, ("Liabilities and Equity", "Equity"), "Retained Earnings", RETAINED_ID, retained)
    cells.add("data", None, ("Liabilities and Equity", "Equity"), "Net Income", None, net_income)
    equity = [e + r + n for e, r, n in zip(equity, retained, net_income)]
    total(("Liabilities and Equity", "Equity"), "Total Equity", equity)
    total(("Liabilities and Equity",), "Total Liabilities and Equity", [li + e for li, e in zip(liabilities, equity)])
    return cells.rows


# -- aging -------------------------------------------------------------------------------------


def open_items(items: Iterable[dict], as_of: date) -> list[dict]:
    """Open invoices or bills from the aging query: base-currency open amount
    (``TransactionAccountingLine.amountunpaid`` on the A/R or A/P line), days
    past due and bucket."""
    out, seen = [], set()
    for item in items:
        doc_id = str(item.get("tran_id") or "")
        if not doc_id or doc_id in seen:
            continue
        seen.add(doc_id)
        balance = abs(amount(item.get("amountunpaid")))
        due = iso_date(item.get("duedate")) or iso_date(item.get("trandate"))
        if balance == 0 or due is None:
            continue
        days = (as_of - due).days
        out.append({**item, "_id": doc_id, "_balance": balance, "_total": abs(amount(item.get("amount"))),
                    "_days": days,
                    "_bucket": 0 if days <= 0 else 1 if days <= 30 else 2 if days <= 60 else 3 if days <= 90 else 4})
    return out


def aging_summary_cells(items: list[dict], tenant_id: str, report_name: str, report_key: str, as_of: date,
                        currency: str) -> list[dict]:
    totals: OrderedDict[str, dict] = OrderedDict()
    for item in items:
        entry = totals.setdefault(str(item.get("entity") or ""), {"name": item.get("entity_name") or "",
                                                                  "buckets": [ZERO] * 5})
        entry["buckets"][item["_bucket"]] += item["_balance"]
    columns = [(t, None, None) for t in AGING_BUCKETS + ("Total",)]
    cells = _Cells(tenant_id, report_name, report_key, columns, None, as_of, None, currency)
    grand = [ZERO] * 6
    for ref, entry in sorted(totals.items(), key=lambda kv: str(kv[1]["name"]).lower()):
        values = entry["buckets"] + [sum(entry["buckets"], ZERO)]
        grand = [g + v for g, v in zip(grand, values)]
        cells.add("data", None, (), entry["name"], ref, [v or None for v in values])
    cells.add("summary", "GrandTotal", (), "TOTAL", None, grand)
    return cells.rows


def aging_detail_cells(items: list[dict], kind: str, tenant_id: str, report_name: str, report_key: str,
                       as_of: date, currency: str) -> list[dict]:
    titles = ("Date", "Transaction Type", "Num", "Name", "Due Date", "Past Due", "Amount", "Open Balance")
    cells = _Cells(tenant_id, report_name, report_key, [(t, None, None) for t in titles], None, as_of, None, currency)
    section_titles = ("Current", "1 - 30 days past due", "31 - 60 days past due", "61 - 90 days past due",
                      "91 or more days past due")
    for bucket, title in enumerate(section_titles):
        docs = sorted((i for i in items if i["_bucket"] == bucket), key=lambda i: (str(i.get("duedate")), i["_id"]))
        for item in docs:
            texts = [str(item.get("trandate") or ""), kind, str(item.get("tranid") or ""),
                     str(item.get("entity_name") or ""), str(item.get("duedate") or ""), str(max(item["_days"], 0))]
            cells.add("data", None, (title,), texts[3], item["_id"], [None] * 6 + [item["_total"], item["_balance"]],
                      texts)
        if docs:
            cells.add("summary", None, (title,), f"Total for {title}", None,
                      [None] * 6 + [sum((i["_total"] for i in docs), ZERO), sum((i["_balance"] for i in docs), ZERO)])
    cells.add("summary", "GrandTotal", (), "TOTAL", None,
              [None] * 6 + [sum((i["_total"] for i in items), ZERO), sum((i["_balance"] for i in items), ZERO)])
    return cells.rows
