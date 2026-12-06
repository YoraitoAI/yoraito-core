"""Xero reports and journals into the normalized tables.

A Xero report is ``Rows`` of ``Header`` (column titles), ``Section`` (a
``Title`` and nested ``Rows``), ``Row`` and ``SummaryRow``. Cells carry the
account id in ``Attributes`` (``{"Id": "account", "Value": <AccountID>}``).
Untitled sections hold totals such as NET PROFIT as plain rows without an
account; those are treated as totals.

Column titles of period reports are period-end dates ("28 Feb 18",
"31 October 2026"); they are parsed to give each column its start and end.
"""

from __future__ import annotations

from calendar import monthrange
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal

from ...money import parse_amount, parse_json_amount
from ..quickbooks.reports import ReportError
from .client import parse_xero_date

CLASSIFICATION = {"ASSET": "Asset", "LIABILITY": "Liability", "EQUITY": "Equity", "REVENUE": "Revenue",
                  "EXPENSE": "Expense"}


def period_end(title: str) -> date | None:
    for fmt in ("%d %b %y", "%d %b %Y", "%d %B %Y", "%d %B %y", "%b %Y", "%B %Y"):
        try:
            parsed = datetime.strptime(title.strip(), fmt).date()
        except ValueError:
            continue
        if fmt in ("%b %Y", "%B %Y"):
            return parsed.replace(day=monthrange(parsed.year, parsed.month)[1])
        return parsed
    return None


def _account_ref(cell: dict) -> str:
    for attribute in cell.get("Attributes") or []:
        if attribute.get("Id") in ("account", "accountID", "AccountID"):
            return attribute.get("Value") or ""
    return ""


def flatten(report: dict) -> tuple[list[str], list[dict]]:
    """``(column titles, rows)``; each row: kind, path, label, ref, group, values (by column index)."""
    titles: list[str] = []
    rows: list[dict] = []

    def walk(items: list[dict], path: list[str]) -> None:
        for item in items or []:
            kind = item.get("RowType")
            cells = item.get("Cells") or []
            if kind == "Header":
                titles[:] = [c.get("Value", "") for c in cells]
            elif kind == "Section":
                title = (item.get("Title") or "").strip()
                walk(item.get("Rows") or [], path + [title] if title else path)
            elif kind in ("Row", "SummaryRow") and cells:
                ref = _account_ref(cells[0])
                is_total = kind == "SummaryRow" or (not ref and not path)
                rows.append({
                    "kind": "summary" if is_total else "data",
                    "path": list(path),
                    "label": (cells[0].get("Value") or "").strip(),
                    "ref": ref,
                    "group": (path[-1] if path else "") if kind == "SummaryRow" else "",
                    "values": [c.get("Value", "") for c in cells],
                })

    walk(report.get("Rows") or [], [])
    return titles, rows


def report_cell_rows(reports: list[dict], tenant_id: str, report_name: str, report_key: str,
                     basis: str | None, currency: str | None) -> list[dict]:
    """``report_cells`` rows from one or more Xero reports of the same kind,
    merged into one table. Columns are ordered by period; a row only in some
    reports gets blanks elsewhere and sits after the last row of its section."""
    order: list[tuple] = []
    meta: dict[tuple, dict] = {}
    values: dict[tuple, dict[str, str]] = {}
    columns: OrderedDict[str, tuple[date | None, date | None]] = OrderedDict()
    for report in reports:
        titles, rows = flatten(report)
        for i, title in enumerate(titles[1:], start=1):
            end = period_end(title)
            columns.setdefault(title, (end.replace(day=1) if end else None, end))
        for row in rows:
            key = (tuple(row["path"]), row["label"], row["ref"], row["kind"])
            if key not in meta:
                meta[key] = row
                # after the last known row in the same section, else at the end
                same = [j for j, k in enumerate(order) if k[0] == key[0]]
                order.insert(same[-1] + 1 if same else len(order), key)
            for i, title in enumerate(titles[1:], start=1):
                if i < len(row["values"]):
                    values.setdefault(key, {})[title] = row["values"][i]
    sorted_columns = sorted(columns.items(), key=lambda kv: (kv[1][1] is None, kv[1][1] or date.max))
    start_all = min((s for _, (s, _) in sorted_columns if s), default=None)
    end_all = max((e for _, (_, e) in sorted_columns if e), default=None)
    out = []
    for row_index, key in enumerate(order, start=1):
        row = meta[key]
        for column_index, (title, (start, end)) in enumerate(sorted_columns, start=1):
            text = (values.get(key) or {}).get(title, "")
            out.append({
                "tenant_id": tenant_id, "source_system": "xero", "report_name": report_name,
                "report_key": report_key, "start_date": start_all, "end_date": end_all, "basis": basis,
                "currency": currency, "row_index": row_index, "row_kind": row["kind"],
                "row_group": row["group"] or None, "row_path": " > ".join(row["path"]) or None,
                "row_label": row["label"] or None, "row_ref": row["ref"] or None,
                "column_index": column_index, "column_key": title, "column_title": title,
                "column_start": start, "column_end": end, "value_text": text or None,
                "value_amount": parse_amount(text) if str(text).strip() else None,
                "source_ref": f"xero:Reports/{report_name}?key={report_key}#row={row_index}&col={column_index}",
            })
    return out


def trial_balance_rows(report: dict, tenant_id: str, accounts: dict[str, dict], as_of: date,
                       currency: str) -> list[dict]:
    """Xero's trial balance has this month's and year-to-date debit and credit;
    the year-to-date columns are the balances as at ``as_of``."""
    titles, rows = flatten(report)
    try:
        debit_col = titles.index("YTD Debit")
        credit_col = titles.index("YTD Credit")
    except ValueError:
        raise ReportError(f"Xero TrialBalance has no YTD columns: {titles}") from None
    out = []
    for i, row in enumerate(rows, start=1):
        if row["kind"] != "data" or not row["ref"]:
            continue
        account = accounts.get(row["ref"], {})
        out.append({
            "tenant_id": tenant_id, "source_system": "xero", "as_of": as_of, "account_id": row["ref"],
            "account_code": account.get("Code") or None,
            "account_name": account.get("Name") or row["label"],
            "account_type": account.get("Type"),
            "classification": CLASSIFICATION.get(account.get("Class", "")),
            "debit": parse_amount(row["values"][debit_col] if debit_col < len(row["values"]) else ""),
            "credit": parse_amount(row["values"][credit_col] if credit_col < len(row["values"]) else ""),
            "currency": currency,
            "source_ref": f"xero:Reports/TrialBalance?date={as_of.isoformat()}#row={i}",
        })
    debit = sum((r["debit"] for r in out), Decimal(0))
    credit = sum((r["credit"] for r in out), Decimal(0))
    if debit != credit:
        raise ReportError(f"Xero TrialBalance does not balance: debits {debit}, credits {credit}")
    return out


def journal_rows(journals: list[dict], tenant_id: str, entity_name: str, currency: str,
                 accounts: dict[str, dict], tracking_order: list[str],
                 contacts: dict[str, tuple[str, str, str]]) -> list[dict]:
    """``general_ledger`` rows from Xero journals.

    ``NetAmount`` is in the base currency, positive for a debit. The first two
    tracking categories (in ``tracking_order``) fill class and location.
    ``contacts`` maps a journal's SourceID to (type, id, name).
    """
    rows = []
    for journal in journals:
        lines = journal.get("JournalLines") or []
        total = sum((parse_json_amount(line.get("NetAmount") or 0) for line in lines), Decimal(0))
        if total != 0:
            raise ReportError(f"Xero journal {journal.get('JournalNumber')} does not balance ({total})")
        journal_date = parse_xero_date(journal.get("JournalDate"))
        if journal_date is None:
            raise ReportError(f"Xero journal {journal.get('JournalNumber')} has no date")
        contact = contacts.get(journal.get("SourceID") or "", (None, None, None))
        for line in lines:
            net = parse_json_amount(line.get("NetAmount") or 0)
            account = accounts.get(line.get("AccountID") or "", {})
            tracking = {t.get("TrackingCategoryID"): t for t in line.get("TrackingCategories") or []}
            first = tracking.get(tracking_order[0]) if tracking_order else None
            second = tracking.get(tracking_order[1]) if len(tracking_order) > 1 else None
            rows.append({
                "tenant_id": tenant_id, "source_system": "xero",
                "transaction_id": journal["JournalID"],
                "transaction_type": journal.get("SourceType") or "MANJOURNAL",
                "line_item_id": line["JournalLineID"],
                "transaction_date": journal_date,
                "doc_number": journal.get("Reference") or None,
                "account_id": line.get("AccountID") or "",
                "account_code": line.get("AccountCode") or account.get("Code"),
                "account_name": line.get("AccountName") or account.get("Name") or "",
                "account_type": line.get("AccountType") or account.get("Type") or "Unknown",
                "account_classification": CLASSIFICATION.get(account.get("Class", "")),
                "debit": net if net > 0 else Decimal(0),
                "credit": -net if net < 0 else Decimal(0),
                "amount": net,
                "currency": currency,
                "transaction_currency": None,
                "exchange_rate": None,
                "entity_name": entity_name,
                "contact_type": contact[0], "contact_id": contact[1], "contact_name": contact[2],
                "class_id": (first or {}).get("TrackingOptionID"), "class_name": (first or {}).get("Option"),
                "location_id": (second or {}).get("TrackingOptionID"), "location_name": (second or {}).get("Option"),
                "memo": line.get("Description") or None,
                "is_adjustment": None,
                "is_deleted": False,
                "updated_at": None,
                "source_ref": f"xero:Journals/{journal.get('JournalNumber')}#{line['JournalLineID']}",
            })
    return rows


AGING_BUCKETS = ("Current", "1 - 30", "31 - 60", "61 - 90", "91 and over")


def aging_cells(invoices: list[dict], tenant_id: str, report_name: str, report_key: str, as_of: date,
                currency: str) -> list[dict]:
    """An aging summary like QuickBooks' (one row per contact, buckets by days
    past due, a TOTAL row) computed from open Xero invoices, because Xero's API
    only ages one contact at a time. Amounts are converted to the base currency."""
    totals: OrderedDict[str, dict] = OrderedDict()
    for invoice in invoices:
        due = parse_xero_date(invoice.get("DueDate")) or parse_xero_date(invoice.get("Date"))
        owed = parse_json_amount(invoice.get("AmountDue") or 0)
        if owed == 0 or due is None:
            continue
        rate = parse_json_amount(invoice.get("CurrencyRate") or 1) or Decimal(1)
        owed = (owed / rate).quantize(Decimal("0.01"))
        days = (as_of - due).days
        bucket = 0 if days <= 0 else 1 if days <= 30 else 2 if days <= 60 else 3 if days <= 90 else 4
        contact = invoice.get("Contact") or {}
        entry = totals.setdefault(contact.get("ContactID", ""), {"name": contact.get("Name", ""),
                                                                 "buckets": [Decimal(0)] * 5})
        entry["buckets"][bucket] += owed
    titles = list(AGING_BUCKETS) + ["Total"]
    out, grand = [], [Decimal(0)] * 6
    rows = sorted(totals.items(), key=lambda kv: kv[1]["name"].lower())
    for row_index, (contact_id, entry) in enumerate(rows, start=1):
        values = entry["buckets"] + [sum(entry["buckets"], Decimal(0))]
        grand = [g + v for g, v in zip(grand, values)]
        out += _aging_row(tenant_id, report_name, report_key, as_of, currency, row_index, "data", None,
                          entry["name"], contact_id, titles, values)
    out += _aging_row(tenant_id, report_name, report_key, as_of, currency, len(rows) + 1, "summary", "GrandTotal",
                      "TOTAL", None, titles, grand)
    return out


def _aging_row(tenant_id, report_name, report_key, as_of, currency, row_index, kind, group, label, ref,
               titles, values):
    return [{
        "tenant_id": tenant_id, "source_system": "xero", "report_name": report_name, "report_key": report_key,
        "start_date": None, "end_date": as_of, "basis": None, "currency": currency, "row_index": row_index,
        "row_kind": kind, "row_group": group, "row_path": None, "row_label": label, "row_ref": ref,
        "column_index": i, "column_key": title, "column_title": title, "column_start": None, "column_end": None,
        "value_text": f"{value:.2f}" if value else None, "value_amount": value if value else None,
        "source_ref": f"xero:Invoices?aged={as_of.isoformat()}#row={row_index}",
    } for i, (title, value) in enumerate(zip(titles, values), start=1)]


def aging_detail_cells(invoices: list[dict], kind: str, tenant_id: str, report_name: str, report_key: str,
                       as_of: date, currency: str) -> list[dict]:
    """One row per open Xero invoice or bill, in sections by age.

    Xero's API ages one contact at a time, so this is built from the same open
    documents used for the summary. Amounts are converted to the base currency.
    """
    titles = ("Date", "Transaction Type", "Num", "Name", "Due Date", "Past Due", "Amount", "Open Balance")
    section_titles = ("Current", "1 - 30 days past due", "31 - 60 days past due", "61 - 90 days past due",
                      "91 or more days past due")
    prepared = []
    for invoice in invoices:
        due = parse_xero_date(invoice.get("DueDate")) or parse_xero_date(invoice.get("Date"))
        owed = parse_json_amount(invoice.get("AmountDue") or 0)
        if owed == 0 or due is None:
            continue
        rate = parse_json_amount(invoice.get("CurrencyRate") or 1) or Decimal(1)
        owed = (owed / rate).quantize(Decimal("0.01"))
        total = (parse_json_amount(invoice.get("Total") or 0) / rate).quantize(Decimal("0.01"))
        days = (as_of - due).days
        bucket = 0 if days <= 0 else 1 if days <= 30 else 2 if days <= 60 else 3 if days <= 90 else 4
        contact = invoice.get("Contact") or {}
        prepared.append({
            "_id": str(invoice.get("InvoiceID") or ""),
            "_number": str(invoice.get("InvoiceNumber") or ""),
            "_date": str(invoice.get("Date") or ""),
            "_due": due.isoformat(),
            "_days": days,
            "_bucket": bucket,
            "_total": total,
            "_balance": owed,
            "_contact": str(contact.get("Name") or ""),
            "_type": "Invoice" if kind == "ACCREC" else "Bill",
        })

    out: list[dict] = []
    index = 0

    def add(kind_row: str, group: str | None, path: str, label: str, ref: str | None,
            texts: list[str], amounts: list[Decimal | None]) -> None:
        nonlocal index
        index += 1
        for column_index, title in enumerate(titles, start=1):
            amount = amounts[column_index - 1]
            out.append({
                "tenant_id": tenant_id, "source_system": "xero", "report_name": report_name,
                "report_key": report_key, "start_date": None, "end_date": as_of, "basis": None,
                "currency": currency, "row_index": index, "row_kind": kind_row,
                "row_group": group, "row_path": path or None, "row_label": label, "row_ref": ref,
                "column_index": column_index, "column_key": title, "column_title": title,
                "column_start": None, "column_end": None,
                "value_text": texts[column_index - 1] or None, "value_amount": amount,
                "source_ref": f"xero:Invoices?aged={as_of.isoformat()}&detail=1#row={index}&col={column_index}",
            })

    for bucket, title in enumerate(section_titles):
        docs = sorted((item for item in prepared if item["_bucket"] == bucket),
                      key=lambda item: (item["_due"], item["_id"]))
        for item in docs:
            add("data", title, title, item["_contact"], item["_id"],
                [item["_date"], item["_type"], item["_number"], item["_contact"], item["_due"],
                 str(max(item["_days"], 0)), f"{item['_total']:.2f}", f"{item['_balance']:.2f}"],
                [None] * 6 + [item["_total"], item["_balance"]])
        if docs:
            add("summary", title, title, f"Total for {title}", None,
                ["", "", "", "", "", "",
                 f"{sum((item['_total'] for item in docs), Decimal(0)):.2f}",
                 f"{sum((item['_balance'] for item in docs), Decimal(0)):.2f}"],
                [None] * 6 + [sum((item["_total"] for item in docs), Decimal(0)),
                              sum((item["_balance"] for item in docs), Decimal(0))])

    add("summary", "GrandTotal", "", "TOTAL", None,
        ["", "", "", "", "", "",
         f"{sum((item['_total'] for item in prepared), Decimal(0)):.2f}",
         f"{sum((item['_balance'] for item in prepared), Decimal(0)):.2f}"],
        [None] * 6 + [sum((item["_total"] for item in prepared), Decimal(0)),
                      sum((item["_balance"] for item in prepared), Decimal(0))])
    return out
