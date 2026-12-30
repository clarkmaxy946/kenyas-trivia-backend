"""A circuit breaker for the model service, shared by every worker through the cache.

After MODEL_BREAKER_FAILURES service failures in a row (timeouts, refused connections,
5xx answers; not cards the checks rejected, nor "busy" answers), the breaker opens: for
MODEL_BREAKER_COOLDOWN_SECONDS nobody calls the service, and jobs fail at once, so waiting
matches show cards_failed within seconds instead of after the 4-minute deadline. Then one
trial call is let through. If it works the breaker closes, if not it opens again.

The counts are approximate under concurrency (cache get and set), which is fine here: a
breaker only needs to notice "the service keeps failing", not count exactly.
"""

import time

from django.conf import settings
from django.core.cache import cache

FAILURES_KEY = "model_breaker:failures"
OPEN_UNTIL_KEY = "model_breaker:open_until"
TRIAL_KEY = "model_breaker:trial"


def _threshold():
    return getattr(settings, "MODEL_BREAKER_FAILURES", 5)


def _cooldown():
    return getattr(settings, "MODEL_BREAKER_COOLDOWN_SECONDS", 30)


def allow_call():
    """May the model service be called now?"""
    open_until = cache.get(OPEN_UNTIL_KEY)
    if open_until is None:
        return True
    if time.time() < open_until:
        return False
    # Half-open: the cool-down is over. Exactly one caller gets the trial call.
    return cache.add(TRIAL_KEY, 1, timeout=_cooldown())


def record_success():
    cache.delete_many([FAILURES_KEY, OPEN_UNTIL_KEY, TRIAL_KEY])


def record_failure():
    failures = (cache.get(FAILURES_KEY) or 0) + 1
    cache.set(FAILURES_KEY, failures, timeout=10 * _cooldown())
    if failures >= _threshold():
        cache.set(OPEN_UNTIL_KEY, time.time() + _cooldown(), timeout=10 * _cooldown())
        cache.delete(TRIAL_KEY)
    return failures


def release_trial():
    """The trial call was answered "busy": that settles nothing, so the next caller may try again."""
    cache.delete(TRIAL_KEY)


def is_open():
    open_until = cache.get(OPEN_UNTIL_KEY)
    return open_until is not None and time.time() < open_until
