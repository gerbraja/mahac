from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import Numeric
from sqlalchemy.types import TypeDecorator

MONEY_QUANT = Decimal("0.0001")
CENTS_QUANT = Decimal("0.01")
ZERO = Decimal("0.0000")


def to_decimal(value: Any, quant: Decimal = MONEY_QUANT) -> Decimal:
    """Convert numeric input to a strictly quantized Decimal (ROUND_HALF_UP)."""
    if value is None:
        return Decimal("0").quantize(quant, rounding=ROUND_HALF_UP)
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid monetary value")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid monetary value: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite monetary value is not allowed: {value!r}")
    return dec.quantize(quant, rounding=ROUND_HALF_UP)


def to_cents(value: Any) -> Decimal:
    """Quantize a monetary amount to 2 decimal places (ROUND_HALF_UP)."""
    return to_decimal(value, CENTS_QUANT)


def dec_to_float(value: Any) -> float:
    """Safely quantize to 4 decimals and convert to float for JSON/legacy interop."""
    return float(to_decimal(value))


class StrictDecimalNumeric(TypeDecorator):
    """
    PostgreSQL NUMERIC(18, 4) column returning exact Decimal values.
    On SQLite, binds normalized string representations so decimal digits never suffer IEEE-754 drift.
    """

    impl = Numeric(18, 4)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect) -> Optional[Any]:
        if value is None:
            return None
        dec = to_decimal(value)
        if dialect.name == "sqlite":
            return str(dec)
        return dec

    def process_result_value(self, value: Any, dialect) -> Optional[Decimal]:
        if value is None:
            return None
        return to_decimal(value)


class MoneyNumeric(TypeDecorator):
    """
    PostgreSQL NUMERIC(18, 4) storage column that preserves exact 4-decimal rounding in DB
    while returning quantized floats for backward-compatible arithmetic/JSON in legacy code.
    """

    impl = Numeric(18, 4)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect) -> Optional[Any]:
        if value is None:
            return None
        dec = to_decimal(value)
        if dialect.name == "sqlite":
            return float(dec)
        return dec

    def process_result_value(self, value: Any, dialect) -> Optional[float]:
        if value is None:
            return None
        return float(to_decimal(value))
