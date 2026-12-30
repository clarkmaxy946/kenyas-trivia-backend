"""Counters that requests arriving at the same moment cannot race past.

Each change is one PostgreSQL statement on users.models.FailureCounter: add 1 and return the
new value, so two requests can never read the same count. Used by the sign-in guard
(users/login_guard.py) and by the atomic rate limits (users/throttles.py). Keys are SHA-256
digests, so no email or address is stored.
"""

import hashlib
from datetime import datetime, timezone

from django.db import connection

from .models import FailureCounter

_PERIODS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_rate(rate):
    """'5/min' -> (5, 60). The same format as DRF's throttle rates."""
    number, period = rate.split("/")
    return int(number), _PERIODS[period.strip()[0].lower()]


def digest(*parts):
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def when(seconds):
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _table():
    return connection.ops.quote_name(FailureCounter._meta.db_table)


def bump(key, expires_at):
    """Add 1 to a counter, creating it at 1, and return the new value, all in one statement."""
    table = _table()
    with connection.cursor() as cursor:
        cursor.execute(
            f'INSERT INTO {table} ("key", "count", "expires_at") VALUES (%s, 1, %s) '
            f'ON CONFLICT ("key") DO UPDATE SET "count" = {table}."count" + 1 RETURNING "count"',
            [key, expires_at],
        )
        return cursor.fetchone()[0]


def bump_and_read(key, expires_at, other_key):
    """bump(key), and in the same statement read another counter (0 if it is missing)."""
    table = _table()
    with connection.cursor() as cursor:
        cursor.execute(
            f'WITH bumped AS (INSERT INTO {table} ("key", "count", "expires_at") VALUES (%s, 1, %s) '
            f'ON CONFLICT ("key") DO UPDATE SET "count" = {table}."count" + 1 RETURNING "count") '
            f'SELECT (SELECT "count" FROM bumped), '
            f'COALESCE((SELECT "count" FROM {table} WHERE "key" = %s), 0)',
            [key, expires_at, other_key],
        )
        return cursor.fetchone()


def give_back(keys):
    """Take 1 off each counter (never below 0)."""
    if not keys:
        return
    with connection.cursor() as cursor:
        cursor.execute(
            f'UPDATE {_table()} SET "count" = "count" - 1 WHERE "key" = ANY(%s) AND "count" > 0', [list(keys)]
        )


def mark(key, expires_at):
    """Create a counter, or move its expiry if it exists (used as a flag)."""
    table = _table()
    with connection.cursor() as cursor:
        cursor.execute(
            f'INSERT INTO {table} ("key", "count", "expires_at") VALUES (%s, 1, %s) '
            f'ON CONFLICT ("key") DO UPDATE SET "expires_at" = EXCLUDED."expires_at"',
            [key, expires_at],
        )


class Window:
    """The fixed time window a rate's counter belongs to, e.g. this minute or this hour."""

    def __init__(self, rate, now):
        self.limit, self.seconds = parse_rate(rate)
        self.index = int(now // self.seconds)
        self.starts = self.index * self.seconds
        self.ends = self.starts + self.seconds
        self.expires_at = when(self.ends)
