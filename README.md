# Kenya's Trivia: Backend

Django + Django REST Framework + PostgreSQL backend for a Kenyan cultural party game
(DeKUT final-year project). Apps: `users`, `matches`, `cards`, `generations`.
Cards come from the card service at `MODEL_SERVER_URL` (the model repository); with it left
empty, a built-in stand-in makes placeholder cards.

## Quick start: the whole system, as it is deployed

    cp deploy/compose.env.example deploy/compose.env      # then fill in the secrets
    cp deploy/postgres.env.example deploy/postgres.env    # the database superuser's password
    docker compose --env-file deploy/compose.env up --build

That starts PostgreSQL 16, Redis 7, the API under gunicorn, two card workers, the card service on
a private network (the model repository must sit beside this one) and Caddy in front. Each
container gets only the secrets it uses: the card service its token, Caddy its address. The API is
at `http://localhost/api/v1/`. `/health/` reports the database, the cache, the card queue and the
worker, to the server machine only (`docker compose ps` shows its verdict; from outside it is a
404). Settings that differ by place (DEBUG, ALLOWED_HOSTS, NUM_PROXIES, the
admin path, a classroom on one Wi-Fi) are in [deploy/README.md](deploy/README.md).

## Running it on this laptop (for debugging)

All commands run from the `kenyastrivia/` folder (the one with `manage.py`).

1. `python -m venv venv`, activate it, then `python -m pip install -r requirements-dev.txt`
2. Copy `.env.example` to `.env` and fill it in. Make a secret with
   `python -c "import secrets; print(secrets.token_urlsafe(60))"`. `DEBUG=True` is allowed only
   while `ALLOWED_HOSTS` names this machine alone; the settings refuse anything else.
3. Create the database named in `.env`, owned by the app's own role (not `postgres`), then
   `python manage.py migrate` and `python manage.py createcachetable` (the rate-limit counters
   live there when Redis is not used).
4. The API: `python manage.py runserver 8001` for debugging, or as it runs for real:
   `waitress-serve --threads=16 --listen=127.0.0.1:8001 kenyastrivia.wsgi:application`.
   The card worker, in a second terminal: `python manage.py run_generation_worker`.
5. Tests: `python manage.py test` (226 tests, PostgreSQL needed: the race tests use real
   connections).

For phones on a real network, use the demo profile instead: `ENV_FILE=.env.demo`
(`.env.demo.example`), with DEBUG off. Port 8000 is left for the card service: set
`MODEL_SERVER_URL` to it and `MODEL_SERVER_TOKEN` to the service's `SERVICE_TOKEN`.

To play a match in the terminal against the running API: `python play.py` (from the repository
root; `--url` changes the address). It continues an unfinished match after a restart.

## The API

Base paths: `/api/v1/users/` and `/api/v1/matches/`. Every error is `{"code": "...", "message": "..."}`.

Match endpoints worth knowing for the app:
- `GET matches/{id}/` is the status poll. It answers `cards_ready`, `cards_failed` and
  `poll_after_ms`, the time to wait before the next poll (1.5 s while cards are made, 3 s while
  the players type team names or between turns, 5 s during a turn, null once the match is over). Send the last `ETag` back as `If-None-Match`: an unchanged
  answer is a bodiless `304 Not Modified`.
- On `cards_failed` in rounds 1 and 2, offer "Try again" (`POST matches/{id}/retry/`).
- The tiebreaker's cards are made only when round 2 ends level, so the app may wait a few seconds
  (`cards_ready: false`) before the tiebreaker. If they cannot be made, the match ends as a draw:
  `result.reason` is `tiebreaker_cards_failed` (otherwise `decided` or `draw`). Tell the players
  why their tie stood.
- `POST matches/{id}/abandon/` gives a match up (a player may have 3 in progress at once).
- `GET matches/{id}/turns/{turn}/card/` returns the card of a turn that is still open, after a crash.
- Creating a match twice returns the same match while it has no team names; the database allows
  one such match per player, however the two requests race.

## Rate limits and sign-in

Every endpoint is rate-limited, per address without a token and per player with one; an IPv6 /64
counts as one address. Override any limit with `THROTTLE_<NAME>` (e.g. `THROTTLE_GUEST=200/hour`
for a classroom on one Wi-Fi). The limits on starting a guest session, signing up, creating a
match and retrying one hold exactly even when many requests arrive at the same moment: they count
in PostgreSQL with one atomic statement (docs/adr/0009). `NUM_PROXIES` must equal the number of proxies in front of Django
(0 direct, 1 behind Caddy).

Sign-in (the API and the admin page) counts failures only (`users/login_guard.py`), on counters
that PostgreSQL increments atomically, so a burst of simultaneous attempts cannot slip past:
- 10 attempts a minute per address and email, right or wrong (DRF's login limit), so a classroom
  sharing one Wi-Fi address does not share one allowance;
- 5 failures a minute per account and address;
- 30 an hour per account. Past that, the owner's trusted devices carry on, and every other attempt
  shares one a minute, so nobody can lock the owner out and a guesser spread over many addresses
  (or sharing a classroom's Wi-Fi with the owner) gets one guess a minute;
- failures per address across every account: 100 an hour for the API, 10 for the admin login,
  so one address cannot try account after account. The owner's trusted devices skip it.

**For the app: keep the device token.** Sign-up and login answer with a `device_token`. Store it
on the phone (next to the refresh token) and send it in every later login body:
`{"email": ..., "password": ..., "device_token": ...}`. Keep whatever the next login returns. This is
what makes the phone "the owner's device" when the account is under attack. A login without it
still works. Changing the account's password revokes every device token; the next login simply
returns a new one.

## Housekeeping

The worker runs `cleanup_old_data` every 10 minutes (`--cleanup-every`; 0 turns it off): old guest
matches, stale matches, expired guest sessions, old jobs, expired login tokens, expired sign-in
counters and expired rate-limit rows. Without a worker, run `python manage.py cleanup_old_data` on
a schedule. If the card service keeps failing, the worker stops calling it for 30 seconds and
fails waiting jobs at once, so the app shows `cards_failed` instead of waiting minutes. A card
service that answers "busy" (503 with `Retry-After`) has not failed: the worker waits its turn.

## Quality checks

- **CI** (`.github/workflows/ci.yml`), on every push: lint, missing migrations,
  `check --deploy` with the demo profile, the full test suite on PostgreSQL 16, Redis, and the
  Docker build.
- **pre-commit** (`.pre-commit-config.yaml`): ruff, gitleaks (refuses keys and `.env` files) and a
  large-file check. Run `pre-commit install` once per clone.
- **Query budgets** (`matches/test_query_budgets.py`): a test fails if a busy endpoint sends more
  SQL statements than its budget. **Race tests** (`matches/test_concurrency.py`): simultaneous
  creates, logins and workers, repeated many times.
- **Performance**: before and after numbers, EXPLAIN plans and how to rerun the load test are in
  [docs/perf/README.md](docs/perf/README.md). Locally, `PROFILE_WITH_SILK=True` records every SQL
  statement per request at `/silk/`; deployed, `SENTRY_DSN` sends errors and request traces.
- **Decisions** made on purpose (trusting the phone's attempt number, polling instead of server
  push, the sign-in guard, the worker) are recorded in [docs/adr/](docs/adr/README.md).
