# 0007 Polling with poll_after_ms and ETags, not server-sent events

**Context.** The status poll is nearly all the traffic. v4 polled every 1.5 s, and every poll locked
the match, recomputed everything with about 20 statements, and wrote `updated_at`.

**Decision.**
- A quiet poll is read-only: one read each of the match, its teams, its turns and its cards
  (`matches/state.py`), no lock, no write. `last_seen` (the phone is still here) is written at most
  every 15 s; `updated_at` now means only that the match changed.
- The answer says when to ask again: `poll_after_ms` is 1500 while cards are made, 5000 during a
  turn, 3000 between turns, and null once the match is over.
- `GET matches/{id}/` sends an ETag; `If-None-Match` with an unchanged answer gets a bodiless 304.

**Why not server-sent events.** They need an async server and a connection held open per phone,
which changes the deployment (ASGI, proxy timeouts) for a game whose state changes a few times a
minute. Measured instead: phones that follow `poll_after_ms` and send ETags more than halved the
requests, and 83% of their polls were 304s (docs/perf/README.md).

**Two roadmap steps deliberately not taken.**
- *A version number for the ETag.* The ETag is a digest of the answer itself, so it changes
  whenever anything the phone sees changes, whoever changed it (a turn, the worker storing a card,
  a job failing). A version number would need bumping in every one of those places, and one missed
  bump would leave a phone showing stale state.
- *Stored team totals.* The poll already reads the match's turns (at most 6) for the open turn and
  the next step, so summing them costs nothing extra, and a stored total could drift from the turns.

**Revisit** if the poll's p95 at classroom size exceeds 50 ms once deployed, or if a second phone
must see changes within a second.
