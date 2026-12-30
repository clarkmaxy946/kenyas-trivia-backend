"""DRF's rate limits, with one change: an IPv6 /64 network counts as one address.

One home or phone connection is handed a whole /64 (about 18 billion billion addresses),
so a limit per full IPv6 address is no limit at all. IPv4 addresses are used as they are.
The address itself comes from DRF's get_ident, so NUM_PROXIES still decides whether
X-Forwarded-For is trusted.
"""

import hashlib
import ipaddress
import math
import time

from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle, UserRateThrottle


def network_of(ident):
    """The address a limit is kept for: an IPv4 address, or the /64 an IPv6 address is in."""
    try:
        ip = ipaddress.ip_address((ident or "").strip())
    except ValueError:
        return ident or ""
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


class NetworkIdentMixin:
    def get_ident(self, request):
        return network_of(super().get_ident(request))


class AnonThrottle(NetworkIdentMixin, AnonRateThrottle):
    pass


class UserThrottle(NetworkIdentMixin, UserRateThrottle):
    pass


class ScopedThrottle(NetworkIdentMixin, ScopedRateThrottle):
    pass


class LoginThrottle(ScopedThrottle):
    """The login scope, counted per address and email instead of per address (v6 analysis, issue 3).

    Every phone on a classroom's Wi-Fi has the same address, so a limit per address was one
    allowance for the whole room: 30 students signing in together got 10 in, and one student's
    typos locked out everyone, the account owner included. Per address and email, each student
    uses only their own. What a per-address limit was for, one address trying account after
    account, is the sign-in guard's failure limit per address (LOGIN_ADDRESS_FAILURE_RATE).
    A body that cannot be parsed raises DRF's ParseError here, a 400, as it would in the view.
    """

    def get_cache_key(self, request, view):
        key = super().get_cache_key(request, view)
        if key is None:
            return None
        data = request.data
        email = data.get("email") if isinstance(data, dict) else None
        account = email.strip().lower() if isinstance(email, str) else ""
        return f"{key}:{hashlib.sha256(account.encode()).hexdigest()[:32]}"


class AtomicScopedThrottle(ScopedThrottle):
    """A view's own limit (throttle_scope) that a burst cannot slip past.

    DRF's ScopedRateThrottle reads a list of timestamps from the cache, checks it and writes it
    back, so requests that arrive together all read the same list and all pass (v5 analysis,
    issue 3: 40 simultaneous guests against a limit of 20 all got through). This one counts in
    PostgreSQL with one statement that adds 1 and returns the new count (users/counters.py),
    so every request sees its own place in the queue, on any cache backend.

    It slides like DRF's: the previous window's count, which can no longer change, is weighted
    by how much of that window is still inside the last period, so the limit cannot double
    across the moment one window ends. A refused request gives its count back at once.
    Used where a request creates rows or model work: guest, signup, match_create, match_retry.
    The rates stay in REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"] (THROTTLE_<NAME> to override).
    """

    def allow_request(self, request, view):
        from . import counters  # imported here, so settings can name this module before apps load

        self.scope = getattr(view, self.scope_attr, None)
        if not self.scope:
            return True
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)
        ident = self.get_cache_key(request, view)
        if ident is None:
            return True

        now = time.time()
        window = counters.Window(self.rate, now)
        base = f"rate:{counters.digest(ident)}"
        key = f"{base}:{window.index}"
        # Kept for two windows: the next window still reads this one's count.
        count, previous = counters.bump_and_read(
            key, counters.when(window.ends + window.seconds), f"{base}:{window.index - 1}"
        )
        still_inside = 1 - (now - window.starts) / window.seconds
        if count + previous * still_inside <= self.num_requests:
            return True

        counters.give_back([key])
        self._wait = self._seconds_until_free(count, previous, window, now)
        return False

    def _seconds_until_free(self, count, previous, window, now):
        room = self.num_requests - count  # what is left once this request is no longer counted
        if previous and room >= 0:
            # The previous window's weight must fall to `room`: previous * (1 - f) <= room.
            free_at = window.starts + (1 - room / previous) * window.seconds
        else:
            free_at = window.ends
        return max(1, math.ceil(free_at - now))

    def wait(self):
        return getattr(self, "_wait", None)


class AtomicLimitsLast:
    """For a view with an AtomicScopedThrottle: ask it last, and only if every other limit allowed
    the request (v6 analysis, issue 9).

    DRF asks every throttle even after one has refused, so a request the address or player floor
    refused still took a place in the atomic limit, which only gives its count back when it
    refuses itself. A busy classroom then used up its guest allowance without getting guests.
    The ordinary throttles are all still asked, so their waits combine as in DRF.
    """

    def check_throttles(self, request):
        ordinary, atomic = [], []
        for throttle in self.get_throttles():
            (atomic if isinstance(throttle, AtomicScopedThrottle) else ordinary).append(throttle)
        waits = [throttle.wait() for throttle in ordinary if not throttle.allow_request(request, self)]
        if not waits:
            waits = [throttle.wait() for throttle in atomic if not throttle.allow_request(request, self)]
        if waits:
            self.throttled(request, max((w for w in waits if w is not None), default=None))
