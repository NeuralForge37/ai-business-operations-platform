"""Database-portable custom SQLAlchemy types, ExactDecimal, and UTC timestamp utilities."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import DateTime, Numeric, String
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator, TypeEngine


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Validate that a datetime is timezone-aware and normalize it to UTC."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Naive datetime is forbidden; provide a timezone-aware UTC datetime.")
    return dt.astimezone(UTC)


def format_utc_canonical(dt: datetime) -> str:
    """Format a timezone-aware datetime to fixed canonical UTC ISO-8601 string."""
    dt_utc = ensure_utc(dt)
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def to_strict_decimal(value: Decimal | str | int) -> Decimal:
    """Convert Decimal/str/int to finite Decimal while rejecting float inputs."""
    if isinstance(value, float):
        raise TypeError("float is forbidden for financial values; pass Decimal or str.")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid decimal value: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError("Non-finite Decimal (NaN/Infinity) is forbidden.")
    return dec


def quantize_decimal(value: Decimal | str | int, scale: int) -> Decimal:
    """Round a strict Decimal to `scale` decimal places using ROUND_HALF_UP."""
    dec = to_strict_decimal(value)
    quantizer = Decimal(10) ** (-scale)
    return dec.quantize(quantizer, rounding=ROUND_HALF_UP)


def quantize_money(value: Decimal | str | int) -> Decimal:
    """Round monetary amount to 2 decimal places (ROUND_HALF_UP)."""
    return quantize_decimal(value, 2)


def quantize_qty(value: Decimal | str | int) -> Decimal:
    """Round item quantity to 3 decimal places (ROUND_HALF_UP)."""
    return quantize_decimal(value, 3)


def quantize_tax_rate(value: Decimal | str | int) -> Decimal:
    """Round tax rate to 4 decimal places (ROUND_HALF_UP)."""
    return quantize_decimal(value, 4)


def quantize_fx_rate(value: Decimal | str | int) -> Decimal:
    """Round FX conversion rate to 6 decimal places (ROUND_HALF_UP)."""
    return quantize_decimal(value, 6)


class UTCDateTime(TypeDecorator[datetime]):
    """Portable UTC timestamp column that rejects naive datetimes and restores UTC on read."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        return ensure_utc(value)

    def process_result_value(
        self, value: datetime | None, dialect: Dialect
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class ExactDecimal(TypeDecorator[Decimal]):
    """Portable exact Decimal column (PostgreSQL NUMERIC / SQLite fixed-point TEXT).

    Because SQLite stores ExactDecimal as normalized TEXT, direct SQL numeric ordering or
    range comparisons (<, <=, >, >=) would evaluate lexicographically and are forbidden.
    All financial aggregation, thresholding, and comparisons MUST happen in Python Decimal.
    """

    impl = String(32)
    cache_ok = True

    class Comparator(TypeDecorator.Comparator[Decimal]):
        def __lt__(self, other: Any) -> Any:
            raise TypeError(
                "Direct SQL '<' on ExactDecimal is forbidden; compare in Python Decimal."
            )

        def __le__(self, other: Any) -> Any:
            raise TypeError(
                "Direct SQL '<=' on ExactDecimal is forbidden; compare in Python Decimal."
            )

        def __gt__(self, other: Any) -> Any:
            raise TypeError(
                "Direct SQL '>' on ExactDecimal is forbidden; compare in Python Decimal."
            )

        def __ge__(self, other: Any) -> Any:
            raise TypeError(
                "Direct SQL '>=' on ExactDecimal is forbidden; compare in Python Decimal."
            )

        def __add__(self, other: Any) -> Any:
            raise TypeError(
                "Direct SQL '+' on ExactDecimal is forbidden; sum in Python Decimal."
            )

        def __sub__(self, other: Any) -> Any:
            raise TypeError(
                "Direct SQL '-' on ExactDecimal is forbidden; subtract in Python Decimal."
            )

    comparator_factory = Comparator

    def __init__(self, precision: int = 14, scale: int = 2) -> None:
        self.precision = precision
        self.scale = scale
        super().__init__()

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(self.precision + 4))
        return dialect.type_descriptor(
            Numeric(precision=self.precision, scale=self.scale, asdecimal=True)
        )

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        q = quantize_decimal(value, self.scale)
        if dialect.name == "sqlite":
            return format(q, "f")
        return q

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
        return quantize_decimal(dec, self.scale)
