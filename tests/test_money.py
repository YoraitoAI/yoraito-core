from decimal import Decimal

import pytest

from yoraito_core.money import parse_amount


@pytest.mark.parametrize(
    "text, expected",
    [
        ("", "0"), (None, "0"), ("-", "0"), ("1,234.56", "1234.56"), ("(99.10)", "-99.10"),
        ("-12", "-12"), ("0.00005", "0.0000"), (7, "7"),
    ],
)
def test_parse_amount(text, expected):
    assert parse_amount(text) == Decimal(expected)


@pytest.mark.parametrize("bad", ["abc", "1.2.3", "NaN", "Infinity"])
def test_rejects_non_amounts(bad):
    with pytest.raises(ValueError):
        parse_amount(bad)


def test_rejects_float():
    with pytest.raises(ValueError):
        parse_amount(0.1)
