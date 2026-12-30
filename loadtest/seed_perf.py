#!/usr/bin/env python3
"""Fill a scratch database to a realistic size, so EXPLAIN shows what the planner does at scale.

  set DB_NAME=kenyas_trivia_perf   (never your real database: this adds 120,000 rows)
  python loadtest/seed_perf.py

10,000 accounts, 10,000 matches in every state and 100,000 card jobs, most of them done.
"""

import os
import random
import sys
import uuid
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "kenyastrivia"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kenyastrivia.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db.models import F  # noqa: E402
from django.utils import timezone  # noqa: E402

from generations.models import GenerationJob, JobStatus  # noqa: E402
from matches.models import Match, MatchStatus  # noqa: E402
from users.models import GuestSession, User  # noqa: E402

if not settings.DATABASES["default"]["NAME"].endswith("_perf"):
    sys.exit("Refusing to seed: set DB_NAME to a scratch database whose name ends in _perf.")

random.seed(7)
now = timezone.now()
BATCH = 2000

if User.objects.count() < 10_000:
    # "!" is an unusable password: nobody can sign in as these.
    User.objects.bulk_create(
        [User(email=f"player{i}@example.com", username=f"Player_{i}", password="!") for i in range(10_000)],
        batch_size=BATCH,
        ignore_conflicts=True,
    )

if Match.objects.count() < 10_000:
    guests = GuestSession.objects.bulk_create([GuestSession() for _ in range(2_000)], batch_size=BATCH)
    users = list(User.objects.values_list("id", flat=True)[:5_000])
    states = [MatchStatus.FINISHED] * 7 + [MatchStatus.ABANDONED, MatchStatus.IN_PROGRESS, MatchStatus.SETUP_FAILED]
    matches = []
    for i in range(10_000):
        owner = {"guest": random.choice(guests)} if i % 3 == 0 else {"user_id": random.choice(users)}
        matches.append(Match(status=random.choice(states), **owner))
    Match.objects.bulk_create(matches, batch_size=BATCH)
    # Spread their timestamps over the last 30 days (auto_now fields are set with update()).
    # last_seen too: it is what the cleanup and resume queries filter on.
    ids = list(Match.objects.values_list("id", flat=True))
    for start in range(0, len(ids), BATCH):
        chunk = ids[start : start + BATCH]
        when = now - timedelta(minutes=random.randint(0, 30 * 24 * 60))
        Match.objects.filter(id__in=chunk).update(updated_at=when, created_at=when, last_seen=when)

if GenerationJob.objects.count() < 100_000:
    done = [JobStatus.SUCCEEDED] * 8 + [JobStatus.FAILED, JobStatus.CANCELLED]
    jobs = []
    for i in range(100_000):
        jobs.append(
            GenerationJob(
                match_id=uuid.uuid4(),
                round_number=random.randint(1, 3),
                status=JobStatus.PENDING if i % 5_000 == 0 else random.choice(done),
            )
        )
    GenerationJob.objects.bulk_create(jobs, batch_size=BATCH)
    ids = list(GenerationJob.objects.values_list("id", flat=True))
    for start in range(0, len(ids), BATCH):
        when = now - timedelta(minutes=random.randint(0, 30 * 24 * 60))
        GenerationJob.objects.filter(id__in=ids[start : start + BATCH]).update(created_at=when, queued_at=when)

# A database seeded before last_seen was set above: line it up with updated_at (idempotent).
Match.objects.update(last_seen=F("updated_at"))

from django.db import connection  # noqa: E402

with connection.cursor() as cursor:
    cursor.execute("ANALYZE")
print(f"users {User.objects.count()}, matches {Match.objects.count()}, jobs {GenerationJob.objects.count()}")
