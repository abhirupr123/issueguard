"""Scales for figures printed in an offer document.

Canonical money is INR, in rupees. A figure printed as 1,200.00 crore is stored
as 12000000000. The printed scale stays on the row, so a reviewer can see the
unit the page used. Ratios use Decimal and round half up to six decimal places,
which is the scale of the NUMERIC columns.
"""

from decimal import ROUND_HALF_UP, Decimal

QUANT = Decimal("0.000001")

# 1 crore = 10,000,000 rupees. 1 lakh = 100,000 rupees.
SCALE_TO_INR: dict[str, Decimal] = {
    "crore": Decimal("10000000"),
    "lakh": Decimal("100000"),
    "thousand": Decimal("1000"),
    "unit": Decimal("1"),
}


def quantize(value: Decimal) -> Decimal:
    return value.quantize(QUANT, rounding=ROUND_HALF_UP)


def parse_number(raw: str) -> Decimal:
    return Decimal(raw.replace(",", "").strip())


def to_inr(amount: Decimal, scale: str) -> Decimal:
    try:
        factor = SCALE_TO_INR[scale]
    except KeyError as exc:
        raise ValueError(f"unknown money scale: {scale}") from exc
    return quantize(amount * factor)
