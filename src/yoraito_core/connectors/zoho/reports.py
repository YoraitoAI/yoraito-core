"""Zoho Books data into the normalized tables.

Zoho's public API has no report endpoints (no trial balance, P&L or balance
sheet), so everything here is built from documented endpoints:

* the general ledger from ``GET /chartofaccounts/accounttransactions`` (every
  posting to an account: invoices, bills, payments, expenses, journals);
* the trial balance, P&L by month and balance sheet by month from that ledger,
  balance-sheet accounts cumulative and income and expense accounts for the
  fiscal year to date, as QuickBooks reports them; earlier years' profit is
  shown as retained earnings, because Zoho closes years without journal entries;
* AR and AP aging (summary and detail) from open invoices and bills.

Amounts are in the organisation's base currency; Decimal throughout.
"""

from __future__ import annotations

from calendar import monthrange
from collections import OrderedDict, defaultdict
from collections.abc import Iterable
from datetime import date
from decimal import Decimal

from ...money import parse_json_amount

ZERO = Decimal(0)

# Zoho account_type -> normalized classification. Unknown types fall back to
# the words in them (see ``classification``).
CLASSIFICATION = {
    "cash": "Asset", "bank": "Asset", "accounts_receivable": "Asset", "other_current_asset": "Asset",
    "stock": "Asset", "payment_clearing": "Asset", "prepaid_card": "Asset", "input_tax": "Asset",
    "fixed_asset": "Asset", "other_asset": "Asset", "intangible_asset": "Asset", "non_current_asset": "Asset",
    "accounts_payable": "Liability", "credit_card": "Liability", "other_current_liability": "Liability",
    "output_tax": "Liability", "overseas_tax_payable": "Liability", "tax_payable": "Liability",
    "long_term_liability": "Liability", "other_liability": "Liability", "non_current_liability": "Liability",
    "equity": "Equity",
    "income": "Revenue", "other_income": "Revenue",
    "expense": "Expense", "cost_of_goods_sold": "Expense", "other_expense": "Expense",
}
CURRENT_ASSETS = {"cash", "bank", "accounts_receivable", "other_current_asset", "stock", "payment_clearing",
                  "prepaid_card", "input_tax"}
FIXED_ASSETS = {"fixed_asset", "intangible_asset"}
CURRENT_LIABILITIES = {"accounts_payable", "credit_card", "other_current_liability", "output_tax",
                       "overseas_tax_payable", "tax_payable"}


def classification(account_type: str | None) -> str | None:
    kind = (account_type or "").strip().lower()
    if kind in CLASSIFICATION:
        return CLASSIFICATION[kind]
    for word, cls in (("asset", "Asset"), ("receivable", "Asset"), ("liabilit", "Liability"),
                      ("payable", "Liability"), ("equity", "Equity"), ("income", "Revenue"),
                      ("revenue", "Revenue"), ("expense", "Expense"), ("cost", "Expense")):
        if word in kind:
            return cls
    return None


def _amount(value) -> Decimal:
    if value is None or value == "":
        return ZERO
    return parse_json_amount(value)


def _date(value) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def month_end(day: date) -> date:
    return day.replace(day=monthrange(day.year, day.month)[1])


def month_starts(start: date, end: date) -> list[date]:
    out, current = [], start.replace(day=1)
    while current <= end:
        out.append(current)
        current = date(current.year + current.month // 12, current.month % 12 + 1, 1)
    return out


def fiscal_year_start(as_of: date, start_month: int) -> date:
    year = as_of.year if as_of.month >= start_month else as_of.year - 1
    return date(year, start_month, 1)


# -- general ledger -------------------------------------------------------------------------


def ledger_rows(transactions: Iterable[dict], account: dict, tenant_id: str, company_name: str,
                currency: str) -> list[dict]:
    """General ledger rows from one account's ``accounttransactions``."""
    account_id = str(account.get("account_id") or "")
    account_type = account.get("account_type") or ""
    seen: dict[str, int] = defaultdict(int)
    rows = []
    for t in transactions:
        if str(t.get("transaction_status") or "").lower() in ("void", "draft"):
            continue
        day = _date(t.get("transaction_date"))
        if day is None:
            continue
        transaction_id = str(t.get("transaction_id") or "")
        debit, credit = _amount(t.get("debit_amount")), _amount(t.get("credit_amount"))
        if debit == 0 and credit == 0 and t.get("amount") not in (None, ""):
            amount = _amount(t.get("amount"))
            debit, credit = (amount, ZERO) if t.get("debit_or_credit") == "debit" else (ZERO, amount)
        line = t.get("categorized_transaction_id")
        if not line:
            seen[transaction_id] += 1
            line = f"{account_id}:{transaction_id}:{seen[transaction_id]}"
        rows.append({
            "tenant_id": tenant_id, "source_system": "zoho", "transaction_id": transaction_id,
            "transaction_type": t.get("transaction_type") or "unknown", "line_item_id": str(line),
            "transaction_date": day, "posting_date": None,
            "doc_number": t.get("entry_number") or t.get("reference_number") or None,
            "account_id": account_id, "account_code": account.get("account_code") or None,
            "account_name": account.get("account_name") or account_id, "account_type": account_type,
            "account_sub_type": None, "account_classification": classification(account_type),
            "debit": debit, "credit": credit, "amount": debit - credit,
            "currency": currency, "transaction_currency": t.get("currency_code") or currency,
            "exchange_rate": None, "entity_name": company_name,
            "contact_type": None, "contact_id": t.get("customer_id") or None, "contact_name": t.get("payee") or None,
            "class_id": None, "class_name": None, "location_id": None, "location_name": None,
            "memo": t.get("description") or None, "is_adjustment": None, "is_deleted": False, "updated_at": None,
            "source_ref": f"zoho:chartofaccounts/accounttransactions?account_id={account_id}#{transaction_id}",
        })
    return rows


# -- balances --------------------------------------------------------------------------------


def _profit(postings: Iterable[tuple[str, date, Decimal]], accounts: dict, start: date | None, end: date) -> Decimal:
    """Credit-positive P&L of postings ``(account_id, date, debit - credit)`` in ``start``..``end``."""
    total = ZERO
    for account_id, day, net in postings:
        if classification((accounts.get(account_id) or {}).get("account_type")) in ("Revenue", "Expense") \
                and (start is None or day >= start) and day <= end:
            total -= net
    return total


def balances(postings: list[tuple[str, date, Decimal]], accounts: dict, as_of: date,
             fiscal_start: date) -> dict[str, Decimal]:
    """Debit-positive balance per account as of ``as_of``: balance-sheet accounts
    cumulative, income and expense accounts from ``fiscal_start``."""
    out: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for account_id, day, net in postings:
        if day > as_of:
            continue
        cls = classification((accounts.get(account_id) or {}).get("account_type"))
        if cls in ("Revenue", "Expense") and day < fiscal_start:
            continue
        out[account_id] += net
    return out


RETAINED_ID = "retained-earnings"
RETAINED_NAME = "Retained Earnings (earlier years' profit)"


def trial_balance_rows(postings: list[tuple[str, date, Decimal]], accounts: dict, tenant_id: str,
                       as_of: date, fiscal_start_month: int, currency: str) -> list[dict]:
    """A trial balance computed from the ledger. Earlier years' profit gets its
    own retained-earnings row so the debits equal the credits."""
    fy_start = fiscal_year_start(as_of, fiscal_start_month)
    bal = balances(postings, accounts, as_of, fy_start)
    retained = _profit(postings, accounts, None, date.fromordinal(fy_start.toordinal() - 1))
    rows = []
    ordered = sorted(bal.items(), key=lambda kv: ((accounts.get(kv[0]) or {}).get("account_code") or "",
                                                  (accounts.get(kv[0]) or {}).get("account_name") or kv[0]))
    for account_id, net in ordered + ([(RETAINED_ID, -retained)] if retained else []):
        if net == 0:
            continue
        account = accounts.get(account_id) or {}
        account_type = "equity" if account_id == RETAINED_ID else account.get("account_type") or ""
        rows.append({
            "tenant_id": tenant_id, "source_system": "zoho", "as_of": as_of, "account_id": account_id,
            "account_code": account.get("account_code") or None,
            "account_name": RETAINED_NAME if account_id == RETAINED_ID else account.get("account_name") or account_id,
            "account_type": account_type, "classification": classification(account_type),
            "debit": net if net > 0 else ZERO, "credit": -net if net < 0 else ZERO, "currency": currency,
            "source_ref": f"zoho:computed/trial_balance?as_of={as_of.isoformat()}#{account_id}",
        })
    return rows


# -- P&L and balance sheet by month ------------------------------------------------------------

PNL_SECTIONS = (  # (title, account types, sign: +1 credit-positive, -1 debit-positive)
    ("Income", {"income"}, 1),
    ("Cost of Goods Sold", {"cost_of_goods_sold"}, -1),
    ("Expenses", {"expense"}, -1),
    ("Other Income", {"other_income"}, 1),
    ("Other Expenses", {"other_expense"}, -1),
)


def _pnl_section(account_type: str) -> str:
    kind = (account_type or "").lower()
    for title, kinds, _ in PNL_SECTIONS:
        if kind in kinds:
            return title
    return "Income" if classification(kind) == "Revenue" else "Expenses"


def _bs_section(account_type: str) -> tuple[str, ...] | None:
    kind = (account_type or "").lower()
    cls = classification(kind)
    if cls == "Asset":
        sub = "Current Assets" if kind in CURRENT_ASSETS else "Fixed Assets" if kind in FIXED_ASSETS else "Other Assets"
        return ("Assets", sub)
    if cls == "Liability":
        sub = "Current Liabilities" if kind in CURRENT_LIABILITIES else "Long-Term Liabilities"
        return ("Liabilities and Equity", "Liabilities", sub)
    if cls == "Equity":
        return ("Liabilities and Equity", "Equity")
    return None


class _Cells:
    """Builds ``report_cells`` rows for one report."""

    def __init__(self, tenant_id: str, report_name: str, report_key: str, columns: list[tuple[str, date, date]],
                 start: date, end: date, basis: str, currency: str) -> None:
        self.args = (tenant_id, report_name, report_key, start, end, basis, currency)
        self.columns = columns
        self.rows: list[dict] = []
        self.index = 0

    def add(self, kind: str, group: str | None, path: tuple[str, ...], label: str, ref: str | None,
            values: list[Decimal | None], texts: list[str] | None = None) -> None:
        """One report row: an amount per column, or text for the columns ``texts`` covers."""
        tenant_id, report_name, report_key, start, end, basis, currency = self.args
        self.index += 1
        texts = texts or []
        for i, ((title, col_start, col_end), value) in enumerate(zip(self.columns, values), start=1):
            text = texts[i - 1] if i <= len(texts) else None if value is None else f"{value:.2f}"
            self.rows.append({
                "tenant_id": tenant_id, "source_system": "zoho", "report_name": report_name,
                "report_key": report_key, "start_date": start, "end_date": end, "basis": basis,
                "currency": currency, "row_index": self.index, "row_kind": kind, "row_group": group,
                "row_path": " > ".join(path) or None, "row_label": label, "row_ref": ref,
                "column_index": i, "column_key": title, "column_title": title,
                "column_start": col_start, "column_end": col_end,
                "value_text": text, "value_amount": value,
                "source_ref": f"zoho:computed/{report_name}?key={report_key}#row={self.index}&col={i}",
            })


def _label(account: dict, account_id: str) -> str:
    return account.get("account_name") or account_id


def _sort_key(accounts: dict):
    return lambda account_id: ((accounts.get(account_id) or {}).get("account_code") or "",
                               _label(accounts.get(account_id) or {}, account_id).lower())


def profit_and_loss_cells(postings: list[tuple[str, date, Decimal]], accounts: dict, tenant_id: str,
                          report_key: str, start: date, end: date, basis: str, currency: str) -> list[dict]:
    """P&L by month with a Total column, laid out like QuickBooks'."""
    months = month_starts(start, end)
    columns = [(f"{m:%b %Y}", m, month_end(m)) for m in months] + [("Total", months[0], month_end(months[-1]))]
    per: dict[str, list[Decimal]] = defaultdict(lambda: [ZERO] * len(months))
    for account_id, day, net in postings:
        account = accounts.get(account_id) or {}
        if classification(account.get("account_type")) not in ("Revenue", "Expense") or not months[0] <= day <= end:
            continue
        per[account_id][(day.year - months[0].year) * 12 + day.month - months[0].month] += net
    cells = _Cells(tenant_id, "ProfitAndLoss", report_key, columns, months[0], month_end(months[-1]), basis, currency)
    totals: dict[str, list[Decimal]] = {}
    for title, _, sign in PNL_SECTIONS:
        ids = sorted((a for a in per if _pnl_section((accounts.get(a) or {}).get("account_type")) == title),
                     key=_sort_key(accounts))
        section = [ZERO] * len(months)
        for account_id in ids:
            values = [-v if sign > 0 else v for v in per[account_id]]
            section = [s + v for s, v in zip(section, values)]
            cells.add("data", None, (title,), _label(accounts.get(account_id) or {}, account_id), account_id,
                      [v or None for v in values] + [sum(values, ZERO)])
        totals[title] = section
        if ids:
            cells.add("summary", title.replace(" ", ""), (title,), f"Total {title}", None,
                      section + [sum(section, ZERO)])
        if title == "Cost of Goods Sold":
            gross = [i - c for i, c in zip(totals["Income"], section)]
            cells.add("summary", "GrossProfit", (), "Gross Profit", None, gross + [sum(gross, ZERO)])
        if title == "Expenses":
            operating = [g - e for g, e in zip(gross, section)]
            cells.add("summary", "NetOperatingIncome", (), "Net Operating Income", None,
                      operating + [sum(operating, ZERO)])
    other = [i - e for i, e in zip(totals["Other Income"], totals["Other Expenses"])]
    if any(other):
        cells.add("summary", "NetOtherIncome", (), "Net Other Income", None, other + [sum(other, ZERO)])
    net = [o + x for o, x in zip(operating, other)]
    cells.add("summary", "NetIncome", (), "Net Income", None, net + [sum(net, ZERO)])
    return cells.rows


def balance_sheet_cells(postings: list[tuple[str, date, Decimal]], accounts: dict, tenant_id: str,
                        report_key: str, start: date, end: date, fiscal_start_month: int, basis: str,
                        currency: str) -> list[dict]:
    """Balance sheet at each month end, laid out like QuickBooks'."""
    months = month_starts(start, end)
    columns = [(f"{m:%b %Y}", m, month_end(m)) for m in months]
    by_col: list[dict[str, Decimal]] = []
    retained, net_income = [], []
    for m in months:
        as_of = min(month_end(m), end)
        fy_start = fiscal_year_start(as_of, fiscal_start_month)
        bal = balances(postings, accounts, as_of, fy_start)
        by_col.append({a: v for a, v in bal.items() if _bs_section((accounts.get(a) or {}).get("account_type"))})
        retained.append(_profit(postings, accounts, None, date.fromordinal(fy_start.toordinal() - 1)))
        net_income.append(_profit(postings, accounts, fy_start, as_of))
    ids = {a for col in by_col for a in col}
    cells = _Cells(tenant_id, "BalanceSheet", report_key, columns, months[0], end, basis, currency)

    def section_rows(path: tuple[str, ...], sign: int) -> list[Decimal]:
        section = [ZERO] * len(months)
        for account_id in sorted((a for a in ids if _bs_section((accounts.get(a) or {}).get("account_type")) == path),
                                 key=_sort_key(accounts)):
            values = [sign * col.get(account_id, ZERO) for col in by_col]
            if any(values):
                section = [s + v for s, v in zip(section, values)]
                cells.add("data", None, path, _label(accounts.get(account_id) or {}, account_id), account_id, values)
        return section

    def total(path: tuple[str, ...], label: str, values: list[Decimal]) -> None:
        cells.add("summary", label.replace(" ", "").replace("-", ""), path, label, None, values)

    assets = [ZERO] * len(months)
    for sub in ("Current Assets", "Fixed Assets", "Other Assets"):
        part = section_rows(("Assets", sub), 1)
        if any(part):
            total(("Assets", sub), f"Total {sub}", part)
        assets = [a + p for a, p in zip(assets, part)]
    total(("Assets",), "Total Assets", assets)
    liabilities = [ZERO] * len(months)
    for sub in ("Current Liabilities", "Long-Term Liabilities"):
        part = section_rows(("Liabilities and Equity", "Liabilities", sub), -1)
        if any(part):
            total(("Liabilities and Equity", "Liabilities", sub), f"Total {sub}", part)
        liabilities = [a + p for a, p in zip(liabilities, part)]
    total(("Liabilities and Equity", "Liabilities"), "Total Liabilities", liabilities)
    equity = section_rows(("Liabilities and Equity", "Equity"), -1)
    cells.add("data", None, ("Liabilities and Equity", "Equity"), "Retained Earnings", RETAINED_ID, retained)
    cells.add("data", None, ("Liabilities and Equity", "Equity"), "Net Income", None, net_income)
    equity = [e + r + n for e, r, n in zip(equity, retained, net_income)]
    total(("Liabilities and Equity", "Equity"), "Total Equity", equity)
    total(("Liabilities and Equity",), "Total Liabilities and Equity",
          [li + e for li, e in zip(liabilities, equity)])
    return cells.rows


# -- aging -------------------------------------------------------------------------------------

AGING_BUCKETS = ("Current", "1 - 30", "31 - 60", "61 - 90", "91 and over")


def open_items(documents: Iterable[dict], id_field: str, as_of: date) -> list[dict]:
    """Open invoices or bills with their base-currency balance, days past due and bucket."""
    out, seen = [], set()
    for doc in documents:
        doc_id = str(doc.get(id_field) or "")
        if not doc_id or doc_id in seen or str(doc.get("status") or "").lower() in ("draft", "void", "paid"):
            continue
        seen.add(doc_id)
        rate = _amount(doc.get("exchange_rate")) or Decimal(1)
        balance = (_amount(doc.get("balance")) * rate).quantize(Decimal("0.01"))
        due = _date(doc.get("due_date")) or _date(doc.get("date"))
        if balance == 0 or due is None:
            continue
        days = (as_of - due).days
        out.append({**doc, "_id": doc_id, "_balance": balance,
                    "_total": (_amount(doc.get("total")) * rate).quantize(Decimal("0.01")), "_days": days,
                    "_bucket": 0 if days <= 0 else 1 if days <= 30 else 2 if days <= 60 else 3 if days <= 90 else 4})
    return out


def aging_summary_cells(items: list[dict], contact_id: str, contact_name: str, tenant_id: str, report_name: str,
                        report_key: str, as_of: date, currency: str) -> list[dict]:
    """One row per customer or vendor, buckets by days past due, a TOTAL row."""
    totals: OrderedDict[str, dict] = OrderedDict()
    for item in items:
        entry = totals.setdefault(str(item.get(contact_id) or ""), {"name": item.get(contact_name) or "",
                                                                    "buckets": [ZERO] * 5})
        entry["buckets"][item["_bucket"]] += item["_balance"]
    columns = [(t, None, None) for t in AGING_BUCKETS + ("Total",)]
    cells = _Cells(tenant_id, report_name, report_key, columns, None, as_of, None, currency)
    grand = [ZERO] * 6
    for ref, entry in sorted(totals.items(), key=lambda kv: kv[1]["name"].lower()):
        values = entry["buckets"] + [sum(entry["buckets"], ZERO)]
        grand = [g + v for g, v in zip(grand, values)]
        cells.add("data", None, (), entry["name"], ref, [v or None for v in values])
    cells.add("summary", "GrandTotal", (), "TOTAL", None, grand)
    return cells.rows


def aging_detail_cells(items: list[dict], kind: str, number_field: str, contact_name: str, tenant_id: str,
                       report_name: str, report_key: str, as_of: date, currency: str) -> list[dict]:
    """One row per open invoice or bill, in sections by age, like QuickBooks' detail report."""
    titles = ("Date", "Transaction Type", "Num", "Name", "Due Date", "Past Due", "Amount", "Open Balance")
    columns = [(t, None, None) for t in titles]
    cells = _Cells(tenant_id, report_name, report_key, columns, None, as_of, None, currency)
    section_titles = ("Current", "1 - 30 days past due", "31 - 60 days past due", "61 - 90 days past due",
                      "91 or more days past due")
    for bucket, title in enumerate(section_titles):
        docs = sorted((i for i in items if i["_bucket"] == bucket), key=lambda i: (str(i.get("due_date")), i["_id"]))
        for item in docs:
            texts = [str(item.get("date") or ""), kind, str(item.get(number_field) or ""),
                     str(item.get(contact_name) or ""), str(item.get("due_date") or ""), str(max(item["_days"], 0))]
            cells.add("data", None, (title,), texts[3], item["_id"], [None] * 6 + [item["_total"], item["_balance"]],
                      texts)
        if docs:
            amount = sum((i["_total"] for i in docs), ZERO)
            balance = sum((i["_balance"] for i in docs), ZERO)
            cells.add("summary", None, (title,), f"Total for {title}", None, [None] * 6 + [amount, balance])
    grand_amount = sum((i["_total"] for i in items), ZERO)
    grand_balance = sum((i["_balance"] for i in items), ZERO)
    cells.add("summary", "GrandTotal", (), "TOTAL", None, [None] * 6 + [grand_amount, grand_balance])
    return cells.rows
