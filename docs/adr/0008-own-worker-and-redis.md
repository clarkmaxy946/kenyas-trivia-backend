# 0008 Our own card worker, not Celery; Redis for the shared counters

**Context.** Card generation runs outside the request: the API writes a job row, a worker calls the
model service. The v4 worker retried at once, asked for the two cards one after the other, and
kept calling a dead service, so one job could hold it for 3 minutes (issue 18).

**Decision.** Keep `run_generation_worker` with the job table as the queue (`skip_locked`, so any
number of workers can run; docker-compose starts two). The worker now:
- backs off with jitter between retries after a service failure, and does not retry answers that
  waiting cannot fix (401, 404); a card the checks rejected is asked for again at once;
- asks for both cards of a round at once (the model service serves two at a time);
- keeps one HTTP connection alive per thread instead of one per card;
- has a circuit breaker (`generations/breaker.py`): after 5 service failures in a row it stops
  calling for 30 s and fails jobs at once, so phones show `cards_failed` within seconds, then lets
  one trial call through. Its state is in the cache, so all workers share it;
- waits when the card service answers "busy" (503 with `Retry-After`), for up to two model
  timeouts per card, without using up a try or counting a failure;
- writes a heartbeat every 30 s that `/health/` reports, and warns when a job has waited over a
  minute.

**Why not Celery, Dramatiq or Django-Q2.** They bring retries and backoff ready-made, but also a
broker to run and watch, and the job table would still be needed for the deadline and "Try
again". At a few jobs a minute the database queue is simpler and already tested.

**Redis.** In docker-compose the cache is Redis (`REDIS_URL`): DRF's rate-limit counters cost no
SQL, and the breaker is shared cheaply. Without Redis (local development, the tests) the database
cache is used and everything still works, at about 6 SQL statements per counter. The sign-in
counters depend on neither (0005).

**Revisit** when jobs need priorities, schedules, or more than a handful of workers.
