"""Exact scalar comparisons and explicit numeric tolerances."""

from decimal import Decimal, InvalidOperation


def to_number(s: str) -> Decimal | None:
    try:
        value = Decimal(s.strip())
        return value if value.is_finite() else None
    except InvalidOperation:
        return None


def is_correct(
    kind: str, gold: str, got: str | None, *,
    absolute_tolerance: float = 0, relative_tolerance: float = 0,
) -> bool:
    if got is None:
        return False
    if kind in {"integer", "number"}:
        expected, actual = to_number(gold), to_number(got)
        if expected is None or actual is None:
            return False
        if kind == "integer":
            return expected == actual and actual == actual.to_integral_value()
        tolerance = max(
            Decimal(str(absolute_tolerance)), abs(expected) * Decimal(str(relative_tolerance))
        )
        return abs(expected - actual) <= tolerance
    return gold.strip().casefold() == got.strip().casefold()


