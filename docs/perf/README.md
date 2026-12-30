# Performance: baseline and results

Every number here came from the scripts in `loadtest/` and the tests in
`kenyastrivia/matches/test_query_budgets.py`, so anyone can run them again. "v4" is the code the
v4 analysis reviewed; "v5" is the code after the roadmap. Both were measured on the same Windows
laptop, against the same PostgreSQL 18, with the load generator on the same machine.

## SQL statements per request (`matches/test_query_budgets.py`)

Sent through the API client, so authentication and the rate-limit bookkeeping count too. CI fails
if an endpoint sends more than its budget.

| Request | v4 | v5, counters in the database cache | v5, counters in Redis (compose) |
|---|---|---|---|
| Status poll during a turn | 20 | 11 | **5** |
| Status poll between turns | 23 | 11 | **5** |
| Status poll during setup | 19 | 12 | 6 |
| Start turn | 30 | 22 | 16 |
| Submit turn | 24 | 15 | 9 |
| Create match | 25 | 24 (19 after v5 issue 3) | 12 (13 after v5 issue 3) |
| Login, wrong password | 27 | 15 (16 after v6 issue 3) | 3 (4 after v6 issue 3) |
| Login, right password | 18 | 20 | 8 |

A quiet poll is now the token's guest session, then the match, its teams, its turns and its
stored cards: no lock and no write (a test checks both). It writes `last_seen` at most every 15
seconds. A right-password login costs 2 more than v4, because the atomic sign-in counters are
handed back and the device is remembered (see docs/adr/0005). After the v6 review a wrong password costs one
statement more, the failure limit per address across accounts; a right password costs the same,
because a sign-in from a new device now hands back its place instead of deleting the shared count.

After the v5 review, creating a match counts its own limit with one atomic statement instead of
DRF's cache counter (docs/adr/0009): 5 fewer statements with the database cache, 1 more with
Redis.

**A 304 saves bytes, not server work** (v5 review, reading note 2). The ETag is compared after
the poll has read the match, so an unchanged poll still runs its 5 to 11 statements. That is
on purpose: the ETag is a digest of the answer (docs/adr/0007), so it can never be stale. The
saving in the load tests came from `poll_after_ms` (fewer polls). If the read ever has to go, a
per-match version number in Redis, bumped by every write, could answer a 304 without PostgreSQL.

## The slow queries, on a seeded database (`loadtest/seed_perf.py`, `loadtest/explain_queries.py`)

10,000 accounts, 10,000 matches and 100,000 card jobs. Full plans: `explain-v4.txt`,
`explain-after.txt` (v5) and `explain-v6.txt` (after the v5 review).

| Query | v4 plan | v4 time | v5 plan | v5 time |
|---|---|---|---|---|
| Login: the account for an email | Seq Scan | 5.1 ms | Index Scan | 0.05 ms |
| Username check | Seq Scan | 4.8 ms | Index Scan (unique_username_ci) | 0.09 ms |
| Worker: the oldest pending job (every second) | Seq Scan + Sort | 11.4 ms | Index Scan (job_pending_oldest_first) | 0.15 ms |
| Cleanup: stale unfinished matches | Seq Scan | 3.9 ms | Bitmap Index Scan (match_status_last_seen) | 3.2 ms* |
| Resume: recent unfinished matches | Seq Scan + Sort | 2.1 ms | Bitmap Index Scan + top-N | 0.42 ms |

\* It returns 2,894 of the 10,000 seeded matches, so most of its time is reading them; the index
removes the scan of the other 7,000.

**After the v5 review** (`explain-v6.txt`, 10,857 matches and 101,587 jobs, cache warm):

| Query | Plan | Time |
|---|---|---|
| Login: the account for an email | Index Scan | 0.09 ms |
| Username check | Index Scan (unique_username_ci) | 0.17 ms |
| Worker: the oldest pending job | Index Scan (job_pending_oldest_first) | 0.12 ms |
| Cleanup: stale unfinished matches | Bitmap Index Scan (match_status_last_seen), 3,751 rows | 4.4 ms |
| Cleanup: card jobs older than 30 days (new index job_created_at) | Bitmap Index Scan, 2,000 rows | 1.0 ms |
| Resume: one player's recent unfinished matches | Index Scan (match_status_last_seen) | 0.16 ms |

Two fixes to the measuring itself (v5 review, issue 13): `seed_perf.py` now sets `last_seen`, so
the stale-match plan reads real stale matches (it read 0 before), and `explain_queries.py` runs
the app's own queries (`services.resumable_matches`, `cleanup.old_jobs`), owner filter included,
so the two cannot drift apart.

## Load test (`loadtest/run_load.py`)

One simulated phone is one match: a status poll every 1.5 s (40 a minute), a turn started and
submitted every 55 s, a new match when one ends. API under waitress (32 threads, one process),
DEBUG off, one card worker with an instant stand-in model.

### Status poll, in milliseconds

| Run | phones served | p50 | p95 | p99 | requests/s |
|---|---|---|---|---|---|
| v4, 30 matches | 30 | 254 | 503 | 990 | 17 |
| v5, 30 matches | 30 | **41** | **103** | **206** | 20 |
| v4, 200 matches | 98 of 200 * | 2,945 | 4,975 | 8,015 | 23 |
| v5, 200 matches | 98 of 200 * | **129** | **442** | **594** | 62 |
| v5, 200 matches, all 200 connected | 200 | 1,004 | 2,476 | 3,303 | 75 |
| v5, 200 matches, phones that honour `poll_after_ms` and ETags | 200 | **121** | 897 | 1,406 | 55 |

\* waitress accepts 100 connections by default; the other 102 phones timed out connecting, in
both versions. The runs after it raise `--connection-limit`.

### What it means

- **The biggest single gain was connection reuse.** On this machine a new PostgreSQL connection
  costs about 75 ms (a new server process on Windows), and v4 opened one per request: an idle
  v4 poll took 124 ms, most of it the connection. `CONN_MAX_AGE=60` removed it.
- **How many matches can it run, and what breaks first?** One waitress process on this laptop
  serves about 75 requests a second before requests queue. Phones polling 40 times a minute need
  about 0.67 requests a second each, so about **110 matches** at once. Phones that follow
  `poll_after_ms` (every 5 s during a turn) and send ETags need about a third of that: **200
  matches** ran with 83% of polls answered by a bodiless 304. What breaks first is the CPU of the
  one Python process (the load generator shared the laptop). In docker-compose, gunicorn starts
  two workers per core plus one, so capacity grows with the cores.
- A classroom (30 matches) is far inside the limit either way: poll p95 103 ms.

## Run them again

    # a scratch database, never the real one
    set DB_NAME=kenyas_trivia_perf
    python kenyastrivia/manage.py migrate && python kenyastrivia/manage.py createcachetable
    python loadtest/seed_perf.py && python loadtest/explain_queries.py v6

    # the API and a worker on that database, then the load
    THROTTLE_ANON=100000/min THROTTLE_GUEST=100000/hour THROTTLE_MATCH_CREATE=100000/hour DEBUG=False \
        waitress-serve --threads=32 --connection-limit=500 --listen=127.0.0.1:8001 kenyastrivia.wsgi:application
    STAND_IN_DELAY_SECONDS=0 python manage.py run_generation_worker --cleanup-every 0
    python loadtest/run_load.py --matches 30 --duration 180 --json loadtest/results/30.json

With docker-compose, `loadtest/locustfile.py` drives the same traffic through Caddy, and the
database has `pg_stat_statements` on: `SELECT query, calls, mean_exec_time FROM
pg_stat_statements ORDER BY total_exec_time DESC LIMIT 5;` lists the queries to EXPLAIN next.
Deployed, set `SENTRY_DSN` to see p95 and p99 per endpoint from real traffic.
