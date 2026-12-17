"""Money helpers. Amounts are integer minor units (cents) everywhere; never floats."""

from __future__ import annotations

from decimal import Decimal


def money(minor: int) -> str:
    """Format cents for humans without floats: 12345 -> "$123.45", -500 -> "-$5.00"."""
    sign = "-" if minor < 0 else ""
    dollars, cents = divmod(abs(minor), 100)
    return f"{sign}${dollars:,}.{cents:02d}"


def dollars_to_minor(dollars: Decimal | int) -> int:
    """Exact conversion of a decimal dollar amount (e.g. from Plaid) to cents.

    Pass a Decimal or int, never a float: parse JSON with `parse_float=Decimal`. Raises if the
    amount has fractions of a cent, rather than rounding money silently.
    """
    if isinstance(dollars, bool) or not isinstance(dollars, (Decimal, int)):
        raise TypeError(f"expected Decimal or int dollars, got {type(dollars).__name__}")
    cents = Decimal(dollars) * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"{dollars} has fractions of a cent")
    return int(cents)
