"""Money helpers: exact dollars -> cents, formatting."""

from __future__ import annotations

from decimal import Decimal

import pytest

from agent_wallet.money import dollars_to_minor, money


@pytest.mark.parametrize(
    ("dollars", "cents"),
    [
        (Decimal("968.6"), 96_860),
        (Decimal("0.01"), 1),
        (Decimal("47647.5"), 4_764_750),
        (100, 10_000),
        (Decimal("-5"), -500),
        (Decimal("0"), 0),
    ],
)
def test_dollars_to_minor_is_exact(dollars: Decimal | int, cents: int) -> None:
    assert dollars_to_minor(dollars) == cents


def test_fractions_of_a_cent_are_refused_not_rounded() -> None:
    with pytest.raises(ValueError, match="fractions of a cent"):
        dollars_to_minor(Decimal("1.005"))


@pytest.mark.parametrize("bad", [968.6, "968.6", True, None])
def test_floats_and_other_types_are_refused(bad: object) -> None:
    with pytest.raises(TypeError):
        dollars_to_minor(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("minor", "text"),
    [(12_345, "$123.45"), (-500, "-$5.00"), (0, "$0.00"), (123_456_789, "$1,234,567.89")],
)
def test_money_formatting(minor: int, text: str) -> None:
    assert money(minor) == text
