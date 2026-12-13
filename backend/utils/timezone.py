"""Colombia (America/Bogota, UTC-5, no DST) and canonical UTC timezone helpers.

All financial closing, commission release, withdrawal window, and withholding tax
cutoffs run in America/Bogota time while database DateTime columns store naive UTC
timestamps generated via ``utc_now()`` across models and SQLite/PostgreSQL.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    BOGOTA_TZ = ZoneInfo("America/Bogota")
except (ZoneInfoNotFoundError, KeyError, Exception):
    # Fallback for minimal Windows/container environments lacking tzdata;
    # Colombia observes permanent UTC-5 with no daylight saving transitions.
    BOGOTA_TZ = timezone(timedelta(hours=-5), name="America/Bogota")

UTC_TZ = timezone.utc


def utc_now() -> datetime:
    """Return current UTC timestamp as naive datetime (compatible with TIMESTAMP WITHOUT TIME ZONE)."""
    return datetime.now(UTC_TZ).replace(tzinfo=None)


def now_bogota() -> datetime:
    """Return current timezone-aware datetime in America/Bogota."""
    return datetime.now(BOGOTA_TZ)


def now_bogota_naive() -> datetime:
    """Return current wall-clock datetime in America/Bogota without tzinfo."""
    return now_bogota().replace(tzinfo=None)


def bogota_datetime_to_utc_naive(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    """Convert an America/Bogota wall-clock date/time to naive UTC for DB queries."""
    local_dt = datetime(year, month, day, hour, minute, second, tzinfo=BOGOTA_TZ)
    return local_dt.astimezone(UTC_TZ).replace(tzinfo=None)


def to_bogota(dt: datetime) -> datetime:
    """Convert a naive-UTC or timezone-aware datetime to aware America/Bogota."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC_TZ)
    return dt.astimezone(BOGOTA_TZ)
