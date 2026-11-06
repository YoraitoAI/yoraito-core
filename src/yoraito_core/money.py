"""Money parsing. Amounts are ``Decimal`` everywhere, never ``float``."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

SCALE = Decimal("0.0001")  # DECIMAL(18,4), as in the PRD's general_ledger table


def parse_amount(value: object) -> Decimal:
    """Parse an amount from a source system.

    Handles blanks (zero), thousands separators, a leading minus and
    accountants' parentheses for negatives. Raises ``ValueError`` on anything
    else rather than guessing.
    """
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value.quantize(SCALE)
    if isinstance(value, int):
        return Decimal(value).quantize(SCALE)
    if isinstance(value, float):
        raise ValueError("refusing float amount; pass the source text instead")
    text = str(value).strip().replace(",", "")
    if text in ("", "-"):
        return Decimal(0)
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"not an amount: {value!r}") from exc
    if not amount.is_finite():
        raise ValueError(f"not an amount: {value!r}")
    return (-amount if negative else amount).quantize(SCALE)


def parse_json_amount(value: object) -> Decimal:
    """Parse an amount a source API sent as a JSON number (QuickBooks entities do).

    ``json`` hands those over as ``float``. ``repr`` of a float is the shortest
    decimal that reads back as the same float, which for amounts with up to 15
    significant digits is exactly the text the API sent, so no binary error
    gets in. Text and ints go through :func:`parse_amount`.
    """
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"not an amount: {value!r}")
        return Decimal(repr(value)).quantize(SCALE)
    return parse_amount(value)
