"""Posting a voucher into TallyPrime (an Import request), as an optional voucher by default.

An optional voucher sits in TallyPrime without touching the books until a person there makes it regular, so nothing
is posted without their say. The reply is read from its counters, never from words in it: a successful import answers
``<CREATED>1</CREATED>...<ERRORS>0</ERRORS>``, so a check for the word "error" would call it a failure (the bug fixed
in YoraitoWork #77, which this module replaces). A reply that carries no counters at all does not say whether the
voucher was posted; it is returned as unconfirmed, so a caller keeping an idempotency key does not send it again
before reading the vouchers back.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # nosec B405 - Tally responses are parsed only in tally/client.py, which refuses any DOCTYPE or ENTITY declaration first
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape, quoteattr  # nosec B406 - escape/quoteattr only write XML; nothing is parsed with xml.sax

from .client import TallyClient
from .masters import parse_date


@dataclass(frozen=True)
class BatchAllocation:
    batch: str
    amount: Decimal              # positive, on the side of its line
    godown: str = ""
    quantity: Decimal | None = None


@dataclass(frozen=True)
class StockAllocation:
    """Part of a ledger line that goes to a stock item: cost added to stock (a journal whose ledger affects inventory
    values), or goods bought. Without a quantity it changes the item's value only."""
    item: str
    amount: Decimal              # positive, on the side of its line
    quantity: Decimal | None = None
    unit: str = ""
    rate: Decimal | None = None
    batches: tuple[BatchAllocation, ...] = ()

    def __post_init__(self) -> None:
        if not self.item.strip():
            raise ValueError("a stock allocation needs a stock item")
        if self.batches:
            total = sum((batch.amount for batch in self.batches), Decimal(0))
            if total != self.amount:
                raise ValueError(f"{self.item}: the batches add up to {total}, the item to {self.amount}")
            if self.quantity is not None and all(batch.quantity is not None for batch in self.batches):
                quantity = sum((batch.quantity for batch in self.batches), Decimal(0))
                if quantity != self.quantity:
                    raise ValueError(f"{self.item}: the batches' quantities add up to {quantity}, the item's to {self.quantity}")


@dataclass(frozen=True)
class VoucherLine:
    ledger: str
    amount: Decimal              # positive; the side is is_deemed_positive
    is_deemed_positive: bool     # Yes for a debit in TallyPrime's import format
    narration: str = ""
    items: tuple[StockAllocation, ...] = ()

    def __post_init__(self) -> None:
        if self.items:
            total = sum((item.amount for item in self.items), Decimal(0))
            if total != self.amount:
                raise ValueError(f"{self.ledger}: the stock items add up to {total}, the line to {self.amount}")


@dataclass(frozen=True)
class Voucher:
    day: date
    voucher_type: str
    narration: str
    lines: list[VoucherLine]
    reference: str = ""
    party_ledger: str = ""
    optional: bool = True

    def __post_init__(self) -> None:
        if not self.voucher_type.strip():
            raise ValueError("a voucher needs a voucher type")
        if len(self.lines) < 2:
            raise ValueError("a voucher needs at least two ledger lines")
        debit = sum((line.amount for line in self.lines if line.is_deemed_positive), Decimal(0))
        credit = sum((line.amount for line in self.lines if not line.is_deemed_positive), Decimal(0))
        if debit != credit:
            raise ValueError(f"the voucher does not balance: debits {debit}, credits {credit}")


def _decimal(value, label: str) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        raise ValueError(f"{label}: not a number ({value!r})") from None


def _stock(data: dict, ledger: str) -> StockAllocation:
    batches = tuple(
        BatchAllocation(str(batch.get("batch") or ""), abs(_decimal(batch.get("amount"), f"{ledger}: batch amount") or Decimal(0)),
                        str(batch.get("godown") or ""), _decimal(batch.get("quantity"), f"{ledger}: batch quantity"))
        for batch in data.get("batches") or []
    )
    for batch in batches:
        if not batch.batch.strip():
            raise ValueError(f"{ledger}: a batch allocation needs a batch name")
    return StockAllocation(str(data.get("item") or ""), abs(_decimal(data.get("amount"), f"{ledger}: item amount") or Decimal(0)),
                           _decimal(data.get("quantity"), f"{ledger}: quantity"), str(data.get("unit") or ""),
                           _decimal(data.get("rate"), f"{ledger}: rate"), batches)


def voucher_from(data: dict) -> Voucher:
    """A voucher from plain data: ``{date, voucher_type, narration, reference?, party_ledger?, optional?,
    lines: [{ledger, amount, is_deemed_positive? (default: amount > 0 is a debit), narration?, items?}]}``.

    ``items`` puts a line on stock items: ``[{item, amount, quantity?, unit?, rate?, batches?: [{batch, amount,
    godown?, quantity?}]}]``, amounts on the line's side. The items must add up to the line, and an item's batches to
    the item. A journal line to a ledger that affects inventory values with items and no quantity adds cost to those
    items (and batches) without moving stock."""
    day = parse_date(str(data.get("date", "")))
    if day is None:
        raise ValueError(f"not a date: {data.get('date')!r}; use YYYY-MM-DD")
    lines = []
    for line in data.get("lines") or []:
        amount = Decimal(str(line["amount"]))
        debit = line.get("is_deemed_positive")
        if debit is None:
            debit = amount > 0
        ledger = str(line["ledger"])
        items = tuple(_stock(item, ledger) for item in line.get("items") or [])
        lines.append(VoucherLine(ledger, abs(amount), bool(debit), str(line.get("narration") or ""), items))
    return Voucher(day, str(data.get("voucher_type") or ""), str(data.get("narration") or ""), lines,
                   str(data.get("reference") or ""), str(data.get("party_ledger") or ""), data.get("optional", True) is not False)


def _quantity(quantity: Decimal | None, unit: str) -> str:
    if quantity is None:
        return ""
    value = f" {quantity.normalize():f} {unit}".rstrip()
    return f"<ACTUALQTY>{escape(value)}</ACTUALQTY><BILLEDQTY>{escape(value)}</BILLEDQTY>"


def _stock_xml(line: VoucherLine) -> str:
    """A line's stock items as TallyPrime's import format nests them under a ledger entry (the inventory allocations of
    a journal), each item's batches in ``BATCHALLOCATIONS.LIST``. Amounts carry the line's sign."""
    sign = -1 if line.is_deemed_positive else 1
    flag = "Yes" if line.is_deemed_positive else "No"
    out = []
    for item in line.items:
        batches = "".join(
            "<BATCHALLOCATIONS.LIST>"
            + (f"<GODOWNNAME>{escape(batch.godown)}</GODOWNNAME>" if batch.godown else "")
            + f"<BATCHNAME>{escape(batch.batch)}</BATCHNAME><AMOUNT>{sign * batch.amount:.2f}</AMOUNT>"
            + _quantity(batch.quantity, item.unit)
            + "</BATCHALLOCATIONS.LIST>"
            for batch in item.batches
        )
        out.append(
            "<INVENTORYALLOCATIONS.LIST>"
            f"<STOCKITEMNAME>{escape(item.item)}</STOCKITEMNAME><ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE>"
            + (f"<RATE>{item.rate.normalize():f}{'/' + escape(item.unit) if item.unit else ''}</RATE>" if item.rate is not None else "")
            + f"<AMOUNT>{sign * item.amount:.2f}</AMOUNT>"
            + _quantity(item.quantity, item.unit)
            + batches
            + "</INVENTORYALLOCATIONS.LIST>"
        )
    return "".join(out)


def import_request(company: str, voucher: Voucher) -> str:
    """The Import Data request for one voucher. TallyPrime's import format writes a debit as a negative AMOUNT with
    ISDEEMEDPOSITIVE Yes, and a credit as a positive AMOUNT with ISDEEMEDPOSITIVE No."""
    lines = "".join(
        "<ALLLEDGERENTRIES.LIST>"
        f"<LEDGERNAME>{escape(line.ledger)}</LEDGERNAME>"
        f"<ISDEEMEDPOSITIVE>{'Yes' if line.is_deemed_positive else 'No'}</ISDEEMEDPOSITIVE>"
        f"<AMOUNT>{(-line.amount if line.is_deemed_positive else line.amount):.2f}</AMOUNT>"
        + (f"<NARRATION>{escape(line.narration)}</NARRATION>" if line.narration else "")
        + _stock_xml(line)
        + "</ALLLEDGERENTRIES.LIST>"
        for line in voucher.lines
    )
    # TallyPrime's Import request (TALLYREQUEST Import, TYPE Data, ID Vouchers). TallyPrime 7.2 answers the older
    # "Import Data" envelope with a bare <RESPONSE>Unknown Request, cannot be processed</RESPONSE> (4 Dec 2026), as it
    # does the old export reports; this form posts, and its reply carries the same counters.
    return (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE><ID>Vouchers</ID>"
        "</HEADER><BODY><DESC><STATICVARIABLES>"
        f"<SVCURRENTCOMPANY>{escape(company)}</SVCURRENTCOMPANY></STATICVARIABLES></DESC><DATA>"
        f"<TALLYMESSAGE xmlns:UDF=\"TallyUDF\"><VOUCHER VCHTYPE={quoteattr(voucher.voucher_type)} ACTION=\"Create\">"
        f"<DATE>{voucher.day:%Y%m%d}</DATE><VOUCHERTYPENAME>{escape(voucher.voucher_type)}</VOUCHERTYPENAME>"
        + ("<ISOPTIONAL>Yes</ISOPTIONAL>" if voucher.optional else "")
        + f"<NARRATION>{escape(voucher.narration)}</NARRATION>"
        + (f"<REFERENCE>{escape(voucher.reference)}</REFERENCE>" if voucher.reference else "")
        + (f"<PARTYLEDGERNAME>{escape(voucher.party_ledger)}</PARTYLEDGERNAME>" if voucher.party_ledger else "")
        + f"{lines}</VOUCHER></TALLYMESSAGE></DATA></BODY></ENVELOPE>"
    )


@dataclass
class ImportReply:
    created: int = 0
    altered: int = 0
    ignored: int = 0
    errors: int = 0
    exceptions: int = 0
    cancelled: int = 0
    voucher_id: str | None = None
    line_errors: list[str] = field(default_factory=list)
    confirmed: bool = True

    @property
    def refusal(self) -> str | None:
        """Why TallyPrime did not post the voucher, or None when it created or altered one with no error."""
        if not self.confirmed:
            return None
        if self.line_errors:
            return "; ".join(self.line_errors)
        if self.errors:
            return f"TallyPrime counted {self.errors} error{'' if self.errors == 1 else 's'}"
        if self.exceptions:
            return f"TallyPrime counted {self.exceptions} exception{'' if self.exceptions == 1 else 's'}"
        if self.created + self.altered == 0:
            return f"TallyPrime posted nothing (created 0, altered 0, ignored {self.ignored}, cancelled {self.cancelled})"
        return None


def parse_reply(root: ET.Element) -> ImportReply:
    """The counters of an import reply (in ``RESPONSE`` or ``IMPORTRESULT``) and any ``LINEERROR`` text."""
    def count(tag: str) -> int | None:
        for elem in root.iter(tag):
            value = (elem.text or "").strip()
            if re.fullmatch(r"-?\d+", value):
                return int(value)
        return None

    line_errors = [elem.text.strip() for elem in root.iter("LINEERROR") if elem.text and elem.text.strip()]
    created, altered, errors = count("CREATED"), count("ALTERED"), count("ERRORS")
    if created is None and altered is None and errors is None and not line_errors:
        return ImportReply(confirmed=False)
    voucher_id = next((elem.text.strip() for elem in root.iter("LASTVCHID") if elem.text and elem.text.strip()), None)
    return ImportReply(created or 0, altered or 0, count("IGNORED") or 0, errors or 0, count("EXCEPTIONS") or 0,
                       count("CANCELLED") or 0, voucher_id if voucher_id not in (None, "0") else None, line_errors)


def import_voucher(client: TallyClient, voucher: Voucher) -> dict:
    """Post one voucher. Raises ValueError with TallyPrime's reason when it refuses; returns the counters, the id it
    gave the voucher, and ``confirmed: False`` when the reply did not say whether it was posted."""
    reply = parse_reply(client.import_data(import_request(client.company, voucher)))
    if reply.refusal:
        raise ValueError(f"TallyPrime refused the voucher: {reply.refusal}")
    return {
        "confirmed": reply.confirmed,
        "created": reply.created,
        "altered": reply.altered,
        "voucher_id": reply.voucher_id,
        "optional": voucher.optional,
        "date": voucher.day.isoformat(),
        "voucher_type": voucher.voucher_type,
        "reference": voucher.reference,
    }
