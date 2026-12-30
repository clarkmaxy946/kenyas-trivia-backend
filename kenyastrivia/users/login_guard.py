"""Limits on failed sign-ins, for the API login and the admin login.

Only failures count, so the account owner's own sign-ins never use up a limit.

* Per account and address: LOGIN_FAILURE_RATE (5 a minute). On the owner's trusted device
  (below) the count is kept per account and device instead, so other people's failures on a
  shared Wi-Fi address do not use up the owner's attempts.
* Per account: LOGIN_ACCOUNT_FAILURE_RATE (30 an hour), from everywhere together. Past it, the
  owner's trusted devices carry on as usual, and every other attempt shares
  LOGIN_SLOW_LANE_RATE (one a minute) for this account. A guesser spread over many addresses
  then gets 60 guesses an hour instead of one per address, and the owner waits a minute at
  most, or not at all on a device that has signed in before.
* Per address across every account: LOGIN_ADDRESS_FAILURE_RATE for the API (100 an hour),
  ADMIN_LOGIN_ADDRESS_FAILURE_RATE for the admin (10 an hour), so one address cannot try a
  password against account after account. A device trusted for the account skips it, so a
  classroom sharing one Wi-Fi address cannot lock the owner out (v6 analysis, issue 3).

Trusted devices (v5 analysis, issue 6). A successful sign-in hands the device a random device
token (the API's `device_token`; a cookie on the admin login), trusted for this account for 30
days. The device sends it with later sign-ins. Trust used to be kept per account and address,
so on a classroom's shared Wi-Fi everyone in the room counted as the owner once the owner had
signed in there. A token can only become trusted by signing in with the right password, so a
made-up one earns nothing. Only a digest of the token is stored. Changing the account's
password revokes every device trusted for it (users.models.User.save; v6 analysis, issue 10).

An IPv6 /64 counts as one address (users/throttles.py).

Every attempt is reserved before the password is checked: one statement adds 1 to each
counter and returns the new value (users/counters.py), so requests that arrive
at the same moment can never read the same count. Past a limit, the reservation is given
back and the attempt refused. A success, or an attempt that never checked a password,
gives its reservations back too. Windows are fixed (one counter per minute or hour), so a
guesser can at most double a limit across the moment one window ends and the next starts.
"""

import logging
import math
import re
import secrets
import time

from django.conf import settings
from django.db.models import Q
from rest_framework.throttling import BaseThrottle

from .counters import Window as _Window
from .counters import bump as _bump
from .counters import digest as _digest
from .counters import give_back as _give_back
from .counters import mark as _mark
from .counters import when as _when
from .models import FailureCounter
from .throttles import network_of

log = logging.getLogger(__name__)

TRUSTED_FOR_SECONDS = 30 * 86400
_DEVICE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def _well_formed(token):
    return isinstance(token, str) and bool(_DEVICE_TOKEN.match(token))


def _device_id(account, token):
    return _digest(account, "device", token)


def _normal(account):
    return account.strip().lower() if isinstance(account, str) else ""


# The scopes that keep trust marks: the API login and the admin login.
TRUST_SCOPES = ("login", "admin")


def _trust_prefix(scope, account):
    # The account comes first in the key, so revoke_trusted_devices can find every device of one
    # account. 32 characters of its digest keep the key within the column's 120.
    return f"{scope}:trust:{_digest(account)[:32]}:"


def _trust_key(scope, account, token):
    return _trust_prefix(scope, account) + _device_id(account, token)


def _trust(scope, account, token):
    _mark(_trust_key(scope, account, token), _when(time.time() + TRUSTED_FOR_SECONDS))


def trust_new_device(account, scope="login"):
    """A new device token, trusted for this account (used when an account is created)."""
    token = secrets.token_urlsafe(32)
    _trust(scope, _normal(account), token)
    return token


def revoke_trusted_devices(account):
    """Forget every device trusted for this account, for the API and the admin alike (called
    when its password changes). One statement, through the key's prefix index."""
    account = _normal(account)
    query = Q()
    for scope in TRUST_SCOPES:
        query |= Q(key__startswith=_trust_prefix(scope, account))
    FailureCounter.objects.filter(query).delete()


class LoginGuard:
    def __init__(self, account, request, scope="login", address_rate=None, device_token=None):
        account = _normal(account)
        # The client's address as DRF's throttles see it (honours NUM_PROXIES), as a /64 for IPv6.
        address = network_of(BaseThrottle().get_ident(request))
        self.scope = scope
        self.address_rate = address_rate
        self.account_id = _digest(account)
        self.pair_id = _digest(account, address)
        self.address_id = _digest(address)
        self.account = account
        self.device_token = device_token if _well_formed(device_token) else None
        self.device_id = _device_id(account, self.device_token) if self.device_token else None
        self.trusted = False  # set by reserve(): did a trusted device send this attempt?
        self.issued_token = None  # set by succeeded(): the device token to hand back
        self._held = []  # counters this attempt has reserved
        self._pair_key = None
        self._settled = False
        self._account_count = 0
        self._account_limit = None

    def _key(self, kind, ident, window=None):
        return f"{self.scope}:{kind}:{ident}" + (f":{window.index}" if window else "")

    def _take(self, key, window):
        count = _bump(key, window.expires_at)
        self._held.append(key)
        return count <= window.limit

    def _refuse(self, window, now):
        self.release()
        return max(1, math.ceil(window.ends - now))

    def _device_is_trusted(self, now):
        if not self.device_id:
            return False  # no query for an attempt without a device token
        key = _trust_key(self.scope, self.account, self.device_token)
        return FailureCounter.objects.filter(key=key, expires_at__gt=_when(now)).exists()

    def reserve(self):
        """Reserve this attempt. Returns 0 if the password may be checked now, otherwise the
        seconds to wait (nothing is left reserved then). Call failed(), succeeded() or
        release() afterwards."""
        now = time.time()
        self.trusted = self._device_is_trusted(now)
        if self.address_rate and not self.trusted:
            window = _Window(self.address_rate, now)
            if not self._take(self._key("address", self.address_id, window), window):
                return self._refuse(window, now)

        window = _Window(settings.LOGIN_FAILURE_RATE, now)
        # The owner's trusted device has its own count; everyone else is counted per address.
        self._pair_key = self._key("pair", self.device_id if self.trusted else self.pair_id, window)
        if not self._take(self._pair_key, window):
            return self._refuse(window, now)

        window = _Window(settings.LOGIN_ACCOUNT_FAILURE_RATE, now)
        key = self._key("account", self.account_id, window)
        self._account_count = _bump(key, window.expires_at)
        self._account_limit = window.limit
        self._held.append(key)
        if self._account_count > window.limit and not self.trusted:
            lane = _Window(settings.LOGIN_SLOW_LANE_RATE, now)
            if not self._take(self._key("slow", self.account_id, lane), lane):
                return self._refuse(lane, now)
        return 0

    def failed(self):
        """The password was wrong: the reservations stay, as the record of the failure."""
        self._settled = True
        if self._account_count == self._account_limit:
            log.warning("Sign-in failure cap reached for one account (%s).", self.account_id[-12:])

    def succeeded(self):
        """Signed in: give every reservation back and trust the device for 30 days. Returns its
        device token: the one it sent, if that was trusted already, otherwise a new one.

        A trusted device's own failure count is forgotten. The count per account and address is
        shared with everyone at that address, so a sign-in from a new device only gives back its
        own place in it: on a classroom's Wi-Fi, the owner signing in on a new phone must not
        hand a guesser in the room a fresh set of guesses (v6 analysis)."""
        if self.trusted:
            _give_back([key for key in self._held if key != self._pair_key])
            FailureCounter.objects.filter(key=self._pair_key).delete()
        else:
            _give_back(self._held)
        self._held = []
        self._settled = True
        token = self.device_token if self.trusted else secrets.token_urlsafe(32)
        _trust(self.scope, self.account, token)
        self.issued_token = token
        return token

    def release(self):
        """No password was checked after all: give the reservations back."""
        _give_back(self._held)
        self._held = []
        self._settled = True

    def release_if_unsettled(self):
        if not self._settled:
            self.release()
