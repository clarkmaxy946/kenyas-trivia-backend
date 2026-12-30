#!/usr/bin/env python3
"""EXPLAIN ANALYZE for the queries that grow with the tables (roadmap phases 5 and 7).

  set DB_NAME=kenyas_trivia_perf      (seeded with loadtest/seed_perf.py)
  python loadtest/explain_queries.py after

Writes docs/perf/explain-<label>.txt. Each query is built by the same code the app runs.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "kenyastrivia"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kenyastrivia.settings")

import django  # noqa: E402

django.setup()

from django.db import transaction  # noqa: E402
from django.db.models import Count  # noqa: E402
from django.utils import timezone  # noqa: E402

from generations.models import GenerationJob, JobStatus  # noqa: E402
from matches import cleanup, services  # noqa: E402
from matches.models import Match  # noqa: E402
from users import lookups  # noqa: E402
from users.models import User  # noqa: E402


def queries():
    now = timezone.now()
    yield "login: the account for an email", lookups.users_with_email("Player4242@Example.com")
    yield "sign-up and username check: is the name taken", lookups.users_with_username("PLAYER_4242")
    yield (
        "worker: the oldest pending job",
        (
            GenerationJob.objects.select_for_update(skip_locked=True)
            .filter(status=JobStatus.PENDING)
            .order_by("created_at")[:1]
        ),
    )
    yield "cleanup: unfinished matches nobody has touched for 3 hours", cleanup.stale_matches(now)
    yield "cleanup: card jobs older than 30 days", cleanup.old_jobs(now)
    # The app's own resume query (matches.services.resumable_matches), for the account that owns
    # the most matches: it has the owner filter the app uses.
    busiest = Match.objects.filter(user__isnull=False).values("user").order_by().annotate(n=Count("id"))
    top = busiest.order_by("-n").first()
    if top is None:
        yield "resume: SKIPPED, no account owns a match here (seed with loadtest/seed_perf.py)", None
        return
    player = User.objects.get(pk=top["user"])
    yield "resume: a player's recent unfinished matches", services.resumable_matches(player, now)


def main():
    label = sys.argv[1] if len(sys.argv) > 1 else "now"
    if not Match.objects.exists():
        # The plans of empty tables say nothing about the app's queries (v6 analysis, issue 11).
        sys.exit("This database has no matches. Seed it first: python loadtest/seed_perf.py (DB_NAME ending in _perf).")
    out = ROOT / "docs" / "perf" / f"explain-{label}.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"EXPLAIN ANALYZE on {Match.objects.count()} matches and {GenerationJob.objects.count()} jobs\n"]
    with transaction.atomic():  # the worker's query takes row locks
        for title, queryset in queries():
            if queryset is None:  # a query this database cannot show
                lines.append(f"=== {title}\n")
                print(title)
                continue
            lines.append(f"=== {title}\n{queryset.query}\n")
            lines.append(queryset.explain(analyze=True, buffers=True) + "\n")
        transaction.set_rollback(True)
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
