# Architecture decision records

One short file per decision made on purpose: the context, the choice, why, and when to revisit it.
An examiner (or a future reviewer) should find a choice here, not an oversight.

| # | Decision | Status |
|---|---|---|
| [0001](0001-lazy-state-checks.md) | Lazy state checks on each call, not a scheduler | Accepted |
| [0002](0002-cards-in-a-table.md) | Cards live in a table, not the cache | Accepted |
| [0003](0003-trust-the-phones-attempt-number.md) | The server trusts the phone's attempt number | Accepted; revisit for a leaderboard |
| [0004](0004-guest-limits-for-a-classroom.md) | Guest limits sized for a classroom | Accepted; revisit before a public launch |
| [0005](0005-sign-in-limits.md) | Own sign-in guard on PostgreSQL counters, not django-axes | Accepted |
| [0006](0006-tiebreaker-without-cards.md) | A tiebreaker without cards ends in a draw, and says why | Accepted |
| [0007](0007-polling-not-server-push.md) | Polling with poll_after_ms and ETags, not server-sent events | Accepted |
| [0008](0008-own-worker-and-redis.md) | Our own card worker, not Celery; Redis for the shared counters | Accepted |
| [0009](0009-atomic-limits-for-open-endpoints.md) | Atomic limits where a request creates rows or model work | Accepted |
