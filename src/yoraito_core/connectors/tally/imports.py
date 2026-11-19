"""Posting a voucher into TallyPrime (Import Data), as an optional voucher by default.

An optional voucher sits in TallyPrime without touching the books until a person there makes it regular, so nothing
is posted without their say. The reply is read from its counters, never from words in it: a successful import answers
``<CREATED>1</CREATED>...<ERRORS>0</ERRORS>``, so a check for the word "error" would call it a failure (the bug fixed
in YoraitoWork #77, which this module replaces). A reply that carries no counters at all does not say whether the
voucher was posted; it is returned as unconfirmed, so a caller keeping an idempotency key does not send it again
before reading the vouchers back.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape, quoteattr

from .client import TallyClient
from .masters import parse_date


@dataclass(frozen=True)
class VoucherLine:
    ledger: str
    amount: Decimal              # positive; the side is is_deemed_positive
    is_deemed_positive: bool     # Yes for a debit in TallyPrime's import format
    narration: str = ""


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


def voucher_from(data: dict) -> Voucher:
    """A voucher from plain data: ``{date, voucher_type, narration, reference?, party_ledger?, optional?,
    lines: [{ledger, amount, is_deemed_positive? (default: amount > 0 is a debit), narration?}]}``."""
    day = parse_date(str(data.get("date", "")))
    if day is None:
        raise ValueError(f"not a date: {data.get('date')!r}; use YYYY-MM-DD")
    lines = []
    for line in data.get("lines") or []:
        amount = Decimal(str(line["amount"]))
        debit = line.get("is_deemed_positive")
        if debit is None:
            debit = amount > 0
        lines.append(VoucherLine(str(line["ledger"]), abs(amount), bool(debit), str(line.get("narration") or "")))
    return Voucher(day, str(data.get("voucher_type") or ""), str(data.get("narration") or ""), lines,
                   str(data.get("reference") or ""), str(data.get("party_ledger") or ""), data.get("optional", True) is not False)


def import_request(company: str, voucher: Voucher) -> str:
    """The Import Data request for one voucher. TallyPrime's import format writes a debit as a negative AMOUNT with
    ISDEEMEDPOSITIVE Yes, and a credit as a positive AMOUNT with ISDEEMEDPOSITIVE No."""
    lines = "".join(
        "<ALLLEDGERENTRIES.LIST>"
        f"<LEDGERNAME>{escape(line.ledger)}</LEDGERNAME>"
        f"<ISDEEMEDPOSITIVE>{'Yes' if line.is_deemed_positive else 'No'}</ISDEEMEDPOSITIVE>"
        f"<AMOUNT>{(-line.amount if line.is_deemed_positive else line.amount):.2f}</AMOUNT>"
        + (f"<NARRATION>{escape(line.narration)}</NARRATION>" if line.narration else "")
        + "</ALLLEDGERENTRIES.LIST>"
        for line in voucher.lines
    )
    # The documented Import Data envelope (help.tallysolutions.com sample-xml), as YoraitoWork sent it.
    return (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA>"
        "<REQUESTDESC><REPORTNAME>Vouchers</REPORTNAME><STATICVARIABLES>"
        f"<SVCURRENTCOMPANY>{escape(company)}</SVCURRENTCOMPANY></STATICVARIABLES></REQUESTDESC><REQUESTDATA>"
        f"<TALLYMESSAGE xmlns:UDF=\"TallyUDF\"><VOUCHER VCHTYPE={quoteattr(voucher.voucher_type)} ACTION=\"Create\">"
        f"<DATE>{voucher.day:%Y%m%d}</DATE><VOUCHERTYPENAME>{escape(voucher.voucher_type)}</VOUCHERTYPENAME>"
        + ("<ISOPTIONAL>Yes</ISOPTIONAL>" if voucher.optional else "")
        + f"<NARRATION>{escape(voucher.narration)}</NARRATION>"
        + (f"<REFERENCE>{escape(voucher.reference)}</REFERENCE>" if voucher.reference else "")
        + (f"<PARTYLEDGERNAME>{escape(voucher.party_ledger)}</PARTYLEDGERNAME>" if voucher.party_ledger else "")
        + f"{lines}</VOUCHER></TALLYMESSAGE></REQUESTDATA></IMPORTDATA></BODY></ENVELOPE>"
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
