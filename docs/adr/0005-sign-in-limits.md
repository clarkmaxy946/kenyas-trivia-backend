# 0005 Own sign-in guard on PostgreSQL counters, not django-axes

**Context.** The v4 guard read a list of failures, checked it, hashed the password and wrote the
list back: 20 simultaneous wrong passwords got 15 checked against a limit of 5 (issue 5). Past the
account cap, every new address got a guess, and IPv6 makes addresses free (issue 6). The admin
guard judged success from the status code and had no per-address limit (issue 4).

**Options.** django-axes (a proven library), counters in Redis, or counters in PostgreSQL.

**Decision.** Keep `users/login_guard.py`, with fixed-window integer counters in the
`users_failurecounter` table. One statement (`INSERT ... ON CONFLICT DO UPDATE ... RETURNING`) adds
1 and returns the new value, so each attempt reserves its place before the password is checked,
and two requests can never see the same count. A success hands its reservation back.

- Per account and address: 5 failures a minute.
- Per account: 30 an hour. Past it, the owner's trusted devices carry on; every other attempt
  shares one attempt a minute (the slow lane).
- A trusted device is one that signed in with the right password in the last 30 days. It holds a
  random `device_token` (the API returns it at sign-up and login; the admin keeps it in a cookie
  limited to the admin path) and sends it with later sign-ins. Only a digest is stored. A trusted
  device's own failures are counted per device, not per address.
- An IPv6 /64 counts as one address, here and in every DRF rate limit (`users/throttles.py`).
- The admin login also has a cap per address across all accounts (10 an hour), and learns the
  outcome from Django's `user_login_failed` and `user_logged_in` signals.

**Why not django-axes.** Its model is to lock an account (or an address) after N failures, which
is the owner lockout v3 had to remove; getting "only failures, per account and address, a slow
lane, trusted devices" means configuring most of it away. **Why not Redis.** Redis would be just
as atomic, but then the guard is only correct where Redis runs, and local development and the
tests have none. PostgreSQL is always there, and the race test runs against it.

**Trade-off, written down.** Fixed windows let a guesser double a limit across the moment one
window ends and the next begins (5 at 11:59:59 and 5 more at 12:00:00). Sliding windows would cost
a second read per counter; the account cap and the slow lane bound the damage anyway.

**Proof.** `matches/test_concurrency.py`: 20 simultaneous wrong passwords give exactly 5 checks and
15 refusals, in each of 20 runs. `users/tests.py`: the slow lane, the trusted device, the /64,
the admin's per-address cap, and a right password without staff rights not counted as a failure.

**Changed after the v5 review (issue 6): trust a device, not an address.** Trust used to be kept per
account and address. On a classroom's shared Wi-Fi every phone has the same public address, so
once the owner signed in there, everyone in the room skipped the slow lane for that account (5
guesses a minute instead of 1), and their failures used up the owner's own 5 a minute. A device
token cannot be shared by being in the same room, and a made-up token is never trusted, because a
token only becomes trusted by signing in with the right password. An app that does not send the
token still works; its owner is simply not recognised once the account is over its cap.
`users/tests.py` covers the shared room, a made-up token, a classmate's failures, and the admin
cookie.

**Changed after the v6 review: a classroom signs in together, and trust ends with the password.**

- **Issue 3.** DRF's login limit (10 attempts a minute) was counted per address, so a whole
  classroom on one Wi-Fi shared it: 30 students signing in together got 10 in, and one student's
  typos locked out the room, the owner's trusted phone included. It is now counted per address
  and email (`users.throttles.LoginThrottle`), so each student uses only their own. What the
  per-address count was for, one address trying account after account, is now a limit on failed
  sign-ins per address across every account, as the admin login already had: 100 an hour for the
  API (`LOGIN_ADDRESS_FAILURE_RATE`). It counts failures only, so a room of correct sign-ins costs
  nothing, and it is fewer guesses than the old 10 a minute allowed (600 an hour). A device
  trusted for the account skips it, on the API and the admin alike, so nobody in the room can
  lock the owner out.
- **A sign-in from a new device** no longer wipes the account-and-address failure count: that
  count is shared with everyone at the address, and wiping it gave a guesser in the same room a
  fresh 5 guesses. Only the sign-in's own place is given back. A trusted device's own count is
  still cleared.
- **Issue 10.** Saving a new password (`User.save` after `set_password`: the admin's form,
  `manage.py changepassword`, the shell) revokes every device trusted for the account. Trust keys
  now start with the account (`<scope>:trust:<account>:<device>`), so one statement removes them
  through the key's prefix index. Putting something derived from the password into the key was
  the other option; it was not taken because Django re-hashes a password when its hashing settings
  change, which would have revoked every device for no reason.

Proof: `matches/test_concurrency.py` (`ClassroomSignInTests`: 30 at once all get in, a
classmate's typos are slowed after 5, the owner's trusted phone and new phone get in, 5 runs);
`users/tests.py` (the limit per address and email, the failure limit per address that the owner
skips, the guesser who gets no fresh guesses, revocation by `save` and by the admin's form).
