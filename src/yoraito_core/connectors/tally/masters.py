"""Tally masters: groups, ledgers and voucher types, and how they classify.

Groups. TallyPrime ships 28 predefined groups, 15 primary and 13 sub-groups
(https://help.tallysolutions.com/ledgers-and-groups-in-tallyprime/, checked
11 Nov 2026). Every ledger sits under a group; user-created groups sit under a
predefined group or are primary groups of their own. A ledger's classification
comes from the nearest predefined group above it:

* Capital Account, Reserves & Surplus -> Equity;
* Loans (Liability) (Bank OD A/c, Secured Loans, Unsecured Loans) and Current
  Liabilities (Duties & Taxes, Provisions, Sundry Creditors) -> Liability;
* Fixed Assets, Investments, Current Assets (Bank Accounts, Cash-in-Hand,
  Deposits (Asset), Loans & Advances (Asset), Stock-in-Hand, Sundry Debtors)
  and Misc. Expenses (ASSET) -> Asset;
* Sales Accounts, Direct Incomes, Indirect Incomes -> Revenue;
* Purchase Accounts, Direct Expenses, Indirect Expenses -> Expense.

Suspense A/c and Branch / Divisions: the documentation puts them in the
Balance Sheet without naming a side. They are classified from the group's own
nature (``ISDEEMEDPOSITIVE``: Yes is the assets side) when Tally sends it, and
as liabilities otherwise, which is where Tally's balance sheet shows them; check
on a real install. User-created primary groups are classified from their nature
the same way (``ISREVENUE`` and ``ISDEEMEDPOSITIVE``: assets, liabilities,
income, expenses). The predefined ledger Profit & Loss A/c sits under Primary
and holds earlier years' profit (same page), so it is Equity.

Predefined groups can be renamed (the documentation recommends against it).
Tally exports every object with a ``RESERVEDNAME`` attribute, which is used
before the name when it is not empty; the page does not explain the attribute,
so that it holds the original name of a renamed predefined group is an
assumption to check.

Amounts: Tally writes credits positive and debits negative, in vouchers
(``ISDEEMEDPOSITIVE`` Yes with a negative ``AMOUNT`` is the debit side in the
sample sales and payment vouchers), in opening balances (a bank's opening debit
is imported as ``<OPENINGBALANCE>-12500``) and in its Trial Balance export
(debit closing balances negative) (sample-xml page and Case Study I). Here
everything is turned debit-positive.

Voucher types. TallyPrime has 24 predefined voucher types; a new one inherits
from the type chosen under "Select type of voucher" (its parent)
(https://help.tallysolutions.com/tally-prime/accounting/voucher-types-tally/).
Only the accounting types post to the books; orders, delivery and receipt
notes, stock journals, memorandum and reversing journal vouchers do not, and
optional vouchers do not affect the books (same page).
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET  # nosec B405 - Tally responses are parsed only in tally/client.py, which refuses any DOCTYPE or ENTITY declaration first
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from ...money import parse_amount

ZERO = Decimal(0)


def norm(name: str | None) -> str:
    """Compare Tally names without case or spacing (``Branch/Divisions`` vs ``Branch / Divisions``)."""
    return re.sub(r"\s+", "", name or "").casefold()


PRIMARY_GROUPS = {  # canonical name -> classification (None: from the group's nature)
    "Branch / Divisions": None,
    "Capital Account": "Equity",
    "Current Assets": "Asset",
    "Current Liabilities": "Liability",
    "Direct Expenses": "Expense",
    "Direct Incomes": "Revenue",
    "Fixed Assets": "Asset",
    "Indirect Expenses": "Expense",
    "Indirect Incomes": "Revenue",
    "Investments": "Asset",
    "Loans (Liability)": "Liability",
    "Misc. Expenses (ASSET)": "Asset",
    "Purchase Accounts": "Expense",
    "Sales Accounts": "Revenue",
    "Suspense A/c": None,
}
SUB_GROUPS = {  # canonical name -> its predefined primary group
    "Bank Accounts": "Current Assets",
    "Bank OD A/c": "Loans (Liability)",
    "Cash-in-Hand": "Current Assets",
    "Deposits (Asset)": "Current Assets",
    "Duties & Taxes": "Current Liabilities",
    "Loans & Advances (Asset)": "Current Assets",
    "Provisions": "Current Liabilities",
    "Reserves & Surplus": "Capital Account",
    "Secured Loans": "Loans (Liability)",
    "Stock-in-Hand": "Current Assets",
    "Sundry Creditors": "Current Liabilities",
    "Sundry Debtors": "Current Assets",
    "Unsecured Loans": "Loans (Liability)",
}
PROFIT_AND_LOSS = "Profit & Loss A/c"
_PREDEFINED = {norm(n): n for n in (*PRIMARY_GROUPS, *SUB_GROUPS)}

# P&L sections, laid out like the other connectors' (QuickBooks') reports.
PNL_SECTION = {
    "Sales Accounts": "Income", "Direct Incomes": "Income",
    "Purchase Accounts": "Cost of Goods Sold", "Direct Expenses": "Cost of Goods Sold",
    "Indirect Expenses": "Expenses", "Indirect Incomes": "Other Income",
}
# Order of the balance-sheet sub-sections; others follow alphabetically.
BS_ORDER = ("Fixed Assets", "Investments", "Current Assets", "Misc. Expenses (ASSET)", "Loans (Liability)",
            "Current Liabilities", "Suspense A/c", "Branch / Divisions", "Capital Account", PROFIT_AND_LOSS)

ACCOUNTING_VOUCHER_TYPES = ("Contra", "Payment", "Receipt", "Journal", "Sales", "Purchase", "Credit Note",
                            "Debit Note", "Payroll")
PREDEFINED_VOUCHER_TYPES = ACCOUNTING_VOUCHER_TYPES + (
    "Memorandum", "Reversing Journal", "Sales Order", "Purchase Order", "Delivery Note", "Receipt Note",
    "Rejections In", "Rejections Out", "Stock Journal", "Physical Stock", "Material In", "Material Out",
    "Job Work In Order", "Job Work Out Order", "Attendance")
_VOUCHER_TYPES = {norm(n): n for n in PREDEFINED_VOUCHER_TYPES}


# -- reading Tally elements -------------------------------------------------------------------


def text(elem: ET.Element | None, tag: str) -> str:
    """Text of the child ``tag`` (stripped), or ``""``."""
    if elem is None:
        return ""
    child = elem.find(tag)
    return (child.text or "").strip() if child is not None else ""


def name_of(elem: ET.Element) -> str:
    """An object's name: the ``NAME`` attribute, else its ``NAME`` (or ``NAME.LIST/NAME``) child."""
    name = (elem.get("NAME") or "").strip()
    if name:
        return name
    for found in elem.iter("NAME"):
        if found.text and found.text.strip():
            return found.text.strip()
    return ""


def yes(value: str | None) -> bool | None:
    value = (value or "").strip().lower()
    return True if value == "yes" else False if value == "no" else None


def parse_date(value: str | None) -> date | None:
    """Tally dates: ``20260401`` in exports, ``1-Apr-2026`` or ``1-Apr-26`` on screen."""
    value = (value or "").strip()
    for fmt in ("%Y%m%d", "%d-%b-%Y", "%d-%b-%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


@dataclass(frozen=True)
class TallyAmount:
    base: Decimal                    # in the company's base currency, credit-positive as Tally writes it
    foreign: Decimal | None = None   # the foreign-currency amount, if the text carried one
    currency: str | None = None      # its symbol
    rate: Decimal | None = None


_NUMBER = re.compile(r"[-+]?\(?[\d,]*\.?\d+\)?")


def _number(value: str) -> Decimal:
    negative = "-" in value
    found = _NUMBER.findall(value.replace("-", ""))
    if not found:
        return ZERO
    amount = parse_amount(found[0])
    return -amount if negative else amount


def parse_tally_amount(value: str | None) -> TallyAmount:
    """An ``AMOUNT`` or ``OPENINGBALANCE`` as Tally writes it.

    Plain amounts are ``-215476.00`` (documented). Foreign-currency entries
    are written ``-$100.00 @ ₹ 83.00/$ = -₹ 8300.00`` in Tally's exports; that
    form is not in the documentation, so it is read defensively: the base
    amount is the part after the last ``=``.
    """
    value = (value or "").strip()
    if not value:
        return TallyAmount(ZERO)
    if "=" not in value:
        return TallyAmount(_number(value))
    head, base = value.rsplit("=", 1)
    foreign_text, _, rate_text = head.partition("@")
    symbol = re.sub(r"[\d\s.,()+-]", "", foreign_text) or None
    rate = _number(rate_text.split("/", 1)[0]) if rate_text else None
    return TallyAmount(_number(base), _number(foreign_text), symbol, rate or None)


def debit_positive(value: str | None) -> Decimal:
    """Tally's credit-positive amount turned debit-positive (base currency)."""
    return -parse_tally_amount(value).base


# -- groups and ledgers -----------------------------------------------------------------------


@dataclass(frozen=True)
class Group:
    name: str
    parent: str
    reserved: str
    guid: str
    is_revenue: bool | None
    deemed_positive: bool | None
    affects_gross_profit: bool | None

    @property
    def canonical(self) -> str:
        return self.reserved or self.name


def group_from(elem: ET.Element) -> Group:
    return Group(name=name_of(elem), parent=text(elem, "PARENT"), reserved=(elem.get("RESERVEDNAME") or "").strip(),
                 guid=text(elem, "GUID"), is_revenue=yes(text(elem, "ISREVENUE")),
                 deemed_positive=yes(text(elem, "ISDEEMEDPOSITIVE")),
                 affects_gross_profit=yes(text(elem, "AFFECTSGROSSPROFIT")))


def _is_top(parent: str) -> bool:
    return norm(parent) in ("", "primary")


@dataclass
class Account:
    """A Tally ledger with everything the reports need to place it."""

    id: str
    name: str
    parent: str                      # immediate group
    primary: str                     # top-level group as Tally shows it (or the ledger itself for P&L A/c)
    classification: str | None       # Asset, Liability, Equity, Revenue, Expense
    nearest: str | None = None       # nearest predefined group (canonical name)
    party: str | None = None         # "Customer" (Sundry Debtors) or "Vendor" (Sundry Creditors)
    pnl_section: str | None = None
    is_profit_and_loss: bool = False
    is_stock: bool = False
    opening: Decimal = ZERO          # debit-positive, at the books' beginning
    closing: Decimal | None = None   # debit-positive, as Tally reported it for the requested date
    gstin: str | None = None
    guid: str = ""
    record: dict = field(default_factory=dict)

    @property
    def bs_path(self) -> tuple[str, ...] | None:
        if self.classification == "Asset":
            return ("Assets", self.primary)
        if self.classification == "Liability":
            return ("Liabilities and Equity", "Liabilities", self.primary)
        if self.classification == "Equity":
            return ("Liabilities and Equity", "Equity")
        return None


def _nature(group: Group) -> str | None:
    if group.is_revenue is True:
        return "Expense" if group.deemed_positive else "Revenue"
    if group.deemed_positive is True:
        return "Asset"
    if group.deemed_positive is False:
        return "Liability"
    return None


class Chart:
    """Groups and ledgers, resolving each ledger to its classification."""

    def __init__(self, groups: list[Group], ledgers: list[ET.Element]) -> None:
        self.groups = {norm(g.name): g for g in groups if g.name}
        self.accounts: dict[str, Account] = {}
        self._by_name: dict[str, Account] = {}
        self.cycles: set[str] = set()
        for elem in ledgers:
            account = self._account(elem)
            if account.name:
                self.accounts[account.id] = account
                self._by_name[norm(account.name)] = account

    def chain(self, group_name: str) -> list[Group]:
        """The group and its ancestors, nearest first."""
        out, seen = [], set()
        current = self.groups.get(norm(group_name))
        while current is not None and norm(current.name) not in seen:
            seen.add(norm(current.name))
            out.append(current)
            if _is_top(current.parent):
                return out
            current = self.groups.get(norm(current.parent))
        if current is not None:
            self.cycles.add(group_name)
        return out

    def place(self, parent: str) -> dict:
        """Classification, primary group and P&L section for something under ``parent``."""
        chain = self.chain(parent)
        names = [norm(g.canonical) for g in chain]
        nearest = next((_PREDEFINED[n] for n in names if n in _PREDEFINED), None)
        top = chain[-1] if chain else None
        primary_key = SUB_GROUPS.get(nearest, nearest) if nearest else None
        classification = PRIMARY_GROUPS.get(primary_key) if primary_key else None
        if classification is None and top is not None:
            classification = _nature(top)
            if classification is None and primary_key in ("Suspense A/c", "Branch / Divisions"):
                classification = "Liability"
        if primary_key in PNL_SECTION:
            section = PNL_SECTION[primary_key]
        elif classification in ("Revenue", "Expense"):
            gross = top.affects_gross_profit if top is not None else None
            section = ("Income" if gross else "Other Income") if classification == "Revenue" else \
                ("Cost of Goods Sold" if gross else "Expenses")
        else:
            section = None
        return {
            "primary": top.name if top is not None else (parent or "Unknown"),
            "classification": classification,
            "nearest": nearest,
            "party": "Customer" if norm("Sundry Debtors") in names else "Vendor" if norm("Sundry Creditors") in names
            else None,
            "pnl_section": section,
            "is_stock": norm("Stock-in-Hand") in names,
        }

    def _account(self, elem: ET.Element) -> Account:
        name = name_of(elem)
        reserved = (elem.get("RESERVEDNAME") or "").strip()
        guid = text(elem, "GUID")
        parent = text(elem, "PARENT")
        gstin = text(elem, "PARTYGSTIN") or next(
            (g.text.strip() for g in elem.iter("GSTIN") if g.text and g.text.strip()), None)
        closing = elem.find("CLOSINGBALANCE")
        record = {"name": name, "reserved_name": reserved or None, "parent": parent, "guid": guid or None,
                  "master_id": text(elem, "MASTERID") or None, "opening_balance": text(elem, "OPENINGBALANCE"),
                  "closing_balance": closing.text.strip() if closing is not None and closing.text else None,
                  "gstin": gstin}
        common = dict(id=guid or name, name=name, parent=parent, opening=debit_positive(text(elem, "OPENINGBALANCE")),
                      closing=debit_positive(closing.text) if closing is not None and closing.text else None,
                      gstin=gstin, guid=guid, record=record)
        if norm(reserved or name) == norm(PROFIT_AND_LOSS) and _is_top(parent):
            return Account(primary=name, classification="Equity", nearest=PROFIT_AND_LOSS, is_profit_and_loss=True,
                           **common)
        return Account(**self.place(parent), **common)

    def get(self, ledger_name: str) -> Account | None:
        return self._by_name.get(norm(ledger_name))

    def parties(self) -> list[Account]:
        return [a for a in self.accounts.values() if a.party]


class VoucherTypes:
    """Each voucher type resolved to the predefined type it descends from."""

    def __init__(self, elements: list[ET.Element]) -> None:
        self.types = {}
        for elem in elements:
            name = name_of(elem)
            if name:
                self.types[norm(name)] = (name, text(elem, "PARENT"), (elem.get("RESERVEDNAME") or "").strip())

    def base(self, name: str) -> str | None:
        """The predefined type (``Sales``, ``Sales Order``, ...), or ``None`` if it cannot be traced."""
        seen = set()
        key = norm(name)
        while key and key not in seen:
            seen.add(key)
            found = self.types.get(key)
            reserved = norm(found[2]) if found else ""
            if reserved in _VOUCHER_TYPES:
                return _VOUCHER_TYPES[reserved]
            if key in _VOUCHER_TYPES and (found is None or not found[1] or norm(found[1]) == key):
                return _VOUCHER_TYPES[key]
            if found is None:
                return _VOUCHER_TYPES.get(key)
            key = norm(found[1])
        return None


# -- company ----------------------------------------------------------------------------------


CURRENCY_SYMBOLS = {"₹": "INR", "rs": "INR", "rs.": "INR", "inr": "INR"}


def currency_code(symbol: str | None) -> str | None:
    """ISO code for Tally's base currency symbol, where it is unambiguous."""
    value = (symbol or "").strip()
    if value.casefold() in CURRENCY_SYMBOLS:
        return CURRENCY_SYMBOLS[value.casefold()]
    if re.fullmatch(r"[A-Za-z]{3}", value):
        return value.upper()
    return None


def company_key(name: str, guid: str | None) -> str:
    """The company's stable id: its GUID, or a slug of its name when Tally sends no GUID."""
    if guid and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", guid):
        return guid.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:80]
    return slug or "name-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
