# Deploying Kenya's Trivia

## The shape

    phones --HTTPS--> Caddy (proxy) --> API (gunicorn) --> PostgreSQL 16
                                          |                Redis 7
                                 card worker x2 --token--> card service (private network only)

`docker-compose.yml` starts exactly this. Copy `compose.env.example` to `compose.env` and
`postgres.env.example` to `postgres.env`, fill in the secrets, then
`docker compose --env-file deploy/compose.env up --build`. The model repository must be checked out
beside this one (`../kenyas-trivia-model`), with its checkpoint in `model/`.

Each container holds only the secrets it uses (v5 analysis, issue 4):

| Container | Gets |
|---|---|
| api, worker, migrate | all of `compose.env` (Django's settings) |
| db | `postgres.env` (the superuser's password) and `DB_NAME`, `DB_USER`, `DB_PASSWORD` for its init script |
| model (card service) | `SERVICE_TOKEN` (the value of `MODEL_SERVER_TOKEN`) and `CKPT` |
| proxy (Caddy) | `SITE_ADDRESS` |

`--env-file` is what lets compose hand those single values out; without it, compose stops and
says so. CI checks the split on every push (`deploy/check_compose_secrets.py`).

## Settings that depend on where it runs

| Setting | On this laptop (`.env`) | Demo or deployed (`compose.env`) |
|---|---|---|
| `DEBUG` | `True` is allowed, but only with local `ALLOWED_HOSTS` | `False` |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1,[::1],10.0.2.2` | your domain or the laptop's Wi-Fi address, plus `localhost` |
| `NUM_PROXIES` | `0` (phones talk to Django directly) | `1` (Caddy is in front) |
| `ADMIN_URL` | `admin/` is fine | a path nobody would guess, e.g. `staff-7f3a/` |
| `USE_HTTPS`, `BEHIND_HTTPS_PROXY` | off | `True` once `SITE_ADDRESS` is a real domain |
| Database role | `trivia_app` (may create the test database) | the init script's role: no superuser, no CREATEDB |

The settings refuse to start with `DEBUG=True` and any host beyond this machine: the moment phones
on a real network can connect, you are on the demo profile. To run the demo profile without
Docker, keep it in its own file and point at it: `ENV_FILE=.env.demo` (see `.env.demo.example`).

## NUM_PROXIES (review issue 21)

`NUM_PROXIES` is how many reverse proxies sit in front of Django. DRF takes the client's address
from that many hops back in `X-Forwarded-For`.

- **Too low** (0 behind Caddy): every player looks like Caddy and the whole world shares one limit.
- **Too high**: a client can write its own `X-Forwarded-For` and pick its address.
- **Exactly 1** with the compose file: Caddy replaces any `X-Forwarded-For` the client sent with the
  address that really connected.

Check it after deploying: call `/api/v1/users/username-available/?username=x` 31 times from one
phone on mobile data, then once from a phone on Wi-Fi. Only the first phone should get a 429. A
request with a made-up `X-Forwarded-For` must still count against its real address.

## A classroom on one Wi-Fi

Every phone in the room reaches the server from the same public address, so they share every
per-address limit: 20 guest sessions an hour, 10 sign-ups an hour, 60 open requests a minute and
100 failed sign-ins an hour across all accounts. For a demo day, raise them in `compose.env` (or
`.env`):

    THROTTLE_GUEST=200/hour
    THROTTLE_SIGNUP=100/hour
    THROTTLE_ANON=300/min
    THROTTLE_LOGIN_ADDRESS_FAILURES=600/hour

Signing in is not shared by the room: the login limit (10 attempts a minute) is counted per
address and email, and failures per account and address (5 a minute), so one student's typos
slow only that student. A phone that has signed in before (it holds a device token) is never
slowed by anyone else, even past the 100 an hour. `matches/test_concurrency.py` plays this out:
30 students sign in at the same moment, one keeps mistyping, and the owner still gets in.

Rehearse with every phone in the room on the one Wi-Fi: no phone should get a 429.

## Before the demo

- `python manage.py check --deploy` with the demo profile prints nothing (CI runs it on every push).
- `GET /health/` answers 200, shows `worker_last_seen_seconds` under a minute and no old pending jobs.
  It answers only on the server itself (from outside, and through Caddy, it is a 404):
  `docker compose exec api python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/health/').read().decode())"`.
  On the laptop without Docker: `curl http://127.0.0.1:8001/health/`.
- Stop the card service mid-match: waiting matches show `cards_failed` within seconds, and "Try
  again" works once it is back (the worker's circuit breaker; docs/adr/0008).
- Rotate `SECRET_KEY` and every password that was ever in a shared zip.
