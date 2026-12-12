"""Shared parsing for planner inputs and persisted values."""

from __future__ import annotations

from datetime import UTC, datetime
from math import isfinite
from typing import Any


def float_or_none(value: Any) -> float | None:
    """Convert a scalar, preserving infinity and NaN for callers with their own bounds."""
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def finite_float(value: Any) -> float | None:
    """Accept only finite scalar readings."""
    number = float_or_none(value)
    return number if number is not None and isfinite(number) else None


def nonnegative_float_or_none(value: Any) -> float | None:
    number = finite_float(value)
    if number is None:
        return None
    return max(number, 0.0)


def parse_datetime(value: Any) -> datetime | None:
    """Preserve the supplied timezone, including naive local timestamps."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def as_utc(value: datetime) -> datetime:
    """Treat naive values as UTC only where the caller expects UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def parse_utc_datetime(value: Any) -> datetime | None:
    """Normalize stored timestamps to UTC."""
    parsed = parse_datetime(value)
    return as_utc(parsed) if parsed is not None else None


def split_entity_values(value: Any) -> list[str]:
    """Keep nonempty configured values, including incomplete mappings."""
    if isinstance(value, str):
        value = value.split(",")
    if isinstance(value, list):
        return [item for raw in value if (item := str(raw).strip())]
    return []


def split_entity_ids(value: Any) -> list[str]:
    """Filter out values without a domain separator."""
    return [item for item in split_entity_values(value) if "." in item]
