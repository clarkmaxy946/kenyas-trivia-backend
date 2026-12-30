# 0009 Atomic limits where a request creates rows or model work

**Context.** DRF's throttles read a list of timestamps from the cache, check it and write it back.
Requests that arrive together all read the same list, so they all pass. The v5 review sent 40
guest requests at once against a limit of 20 an hour: all 40 got through with the database cache,
and 20 to 36 with Redis. 30 sign-ups at once against 10 an hour gave 15 to 19 accounts (issue 3).

**Decision.** The four limits in front of requests that create rows or queue model work (guest,
signup, match_create, match_retry) use `users.throttles.AtomicScopedThrottle`. It counts in the
same table as the sign-in guard (0005), with one PostgreSQL statement that adds 1 and returns the
new count (`users/counters.py`), so every request sees its own place in the queue. It slides like
DRF's limit: the previous window's count is weighted by how much of that window is still inside
the last period, so the limit cannot double at the hour. A refused request gives its count back,
and the 429 keeps `Retry-After`. The rates and their `THROTTLE_<NAME>` overrides are unchanged.

**Why.** The burst is the one attack that costs something here: each guest's first match is model
work. PostgreSQL rather than Redis, so the limit holds the same way on the laptop (no Redis), in
compose and in the tests. These requests are rare (a few per player per hour), so the extra
statement does not show in capacity; the status poll is untouched.

**Asked last (after the v6 review, issue 9).** DRF asks every throttle on a view, even after one
has refused. A request the address or player floor refused therefore still took a place in the
atomic limit, which gives its count back only when it refuses itself: with the floor at 5 a
minute, 10 guest calls made 5 guests and left the guest count at 10. The four views now use
`users.throttles.AtomicLimitsLast`, which asks the ordinary throttles first (all of them, so their
waits still combine) and the atomic one only if they all allowed the request.

**Not changed.** The per-address and per-player floors (anon, user) and the username check,
refresh and logout limits stay DRF's: a few requests over during a burst cost nothing.

**Proof.** `matches/test_concurrency.py`: 40 guests at once create exactly 20, on the database
cache and on another cache; 30 sign-ups at once create exactly 10. Query budgets: create match
19 statements with the database cache (was 24) and 13 without it (was 12).

Every window is chosen by the server's clock. With one API machine that is exact; with several,
their clocks must agree to a second or two (v6 analysis, an informational note).
`users/tests.py` has the floor-first case: 10 calls past a floor of 5 make 5 guests and a count of 5.
