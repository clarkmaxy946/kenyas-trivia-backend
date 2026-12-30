"""CI check: each docker-compose container holds only the secrets it uses (v5 analysis, issue 4).

    docker compose --env-file deploy/compose.env config --format json | python deploy/check_compose_secrets.py

Reads the resolved compose file (env files already merged into each service's environment) and
fails if a secret reaches a container that has no use for it.
"""

import json
import sys

# Who may hold what. A container not listed for a secret must not have it.
ALLOWED = {
    "SECRET_KEY": {"api", "worker", "migrate"},
    "DB_PASSWORD": {"api", "worker", "migrate", "db"},
    "POSTGRES_PASSWORD": {"db"},
    "MODEL_SERVER_TOKEN": {"api", "worker", "migrate"},
    "SERVICE_TOKEN": {"model"},
}
# The two containers that need least: everything they hold, by name.
ONLY = {
    "model": {"SERVICE_TOKEN", "CKPT"},
    "proxy": {"SITE_ADDRESS"},
}


def main():
    services = json.load(sys.stdin)["services"]
    problems = []
    for name, service in services.items():
        env = set(service.get("environment") or {})
        for secret, allowed in ALLOWED.items():
            if secret in env and name not in allowed:
                problems.append(f"{name} holds {secret}")
        if name in ONLY and env - ONLY[name]:
            problems.append(f"{name} holds more than it needs: {sorted(env - ONLY[name])}")
    for secret in ("SECRET_KEY", "POSTGRES_PASSWORD", "SERVICE_TOKEN"):
        if not any(secret in (s.get("environment") or {}) for s in services.values()):
            problems.append(f"no container holds {secret}: the compose file lost it")
    if problems:
        print("\n".join(problems))
        sys.exit(1)
    print(f"ok: {len(services)} services, each with only the secrets it uses")


if __name__ == "__main__":
    main()
