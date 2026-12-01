"""The demo clock runs from a fixed Taipei rehearsal start after reset."""

import sqlite3
from datetime import datetime, timedelta, timezone

# Taiwan has used UTC+08:00 year-round since 1979. A fixed offset also works
# on Windows installations without the IANA timezone database.
TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")
DEMO_START = datetime(2026, 12, 4, 14, tzinfo=TAIPEI)


def timestamp(value: datetime) -> str:
    """Use one offset and precision so SQLite text comparisons sort by time."""
    if value.utcoffset() is None:
        raise ValueError("a timezone-aware datetime is required")
    return value.astimezone(TAIPEI).isoformat(timespec="microseconds")


def now(conn: sqlite3.Connection) -> datetime:
    offset = conn.execute("SELECT clock_offset_minutes FROM demo_state WHERE id = 1").fetchone()[0]
    return datetime.now(TAIPEI) + timedelta(minutes=offset)


def advance(conn: sqlite3.Connection, minutes: int) -> datetime:
    if type(minutes) is not int:
        raise ValueError("minutes must be a whole number")
    conn.execute("UPDATE demo_state SET clock_offset_minutes = clock_offset_minutes + ? WHERE id = 1", (minutes,))
    return now(conn)


def reset_clock(conn: sqlite3.Connection) -> None:
    offset = (DEMO_START - datetime.now(TAIPEI)) / timedelta(minutes=1)
    conn.execute("UPDATE demo_state SET clock_offset_minutes = ? WHERE id = 1", (offset,))


def get_cooldown_seconds(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT cooldown_seconds FROM demo_state WHERE id = 1").fetchone()[0]


def set_cooldown_seconds(conn: sqlite3.Connection, seconds: int) -> None:
    if type(seconds) is not int or seconds < 0:
        raise ValueError("cooldown must be a whole, nonnegative number of seconds")
    conn.execute("UPDATE demo_state SET cooldown_seconds = ? WHERE id = 1", (seconds,))
