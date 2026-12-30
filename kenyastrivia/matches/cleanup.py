from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from generations.models import GenerationJob, JobStatus
from users.models import FailureCounter, GuestSession

from .models import Match
from .models import MatchStatus as S

FINISHED_GUEST_KEEP = timedelta(minutes=10)
UNFINISHED_KEEP = timedelta(hours=3)
JOB_KEEP = timedelta(days=30)

UNFINISHED_STATES = [S.SETTING_UP, S.WAITING_FOR_CARDS, S.IN_PROGRESS, S.SETUP_FAILED, S.ABANDONED]
DATABASE_CACHE = "django.core.cache.backends.db.DatabaseCache"


def _deleted(queryset, model):
    """Delete and return how many rows of `model` went (cascaded rows are not counted)."""
    _, per_model = queryset.delete()
    return per_model.get(model._meta.label, 0)


def stale_matches(now):
    """Unfinished matches whose phone has not been heard from for UNFINISHED_KEEP.
    Served by the match_status_last_seen index."""
    return Match.objects.filter(status__in=UNFINISHED_STATES, last_seen__lt=now - UNFINISHED_KEEP)


def old_jobs(now):
    """Card jobs older than JOB_KEEP. Served by the job_created_at index."""
    return GenerationJob.objects.filter(created_at__lt=now - JOB_KEEP)


def _delete_expired_cache_rows(now):
    """Expired rate-limit counters. Django's database cache only removes them once the table
    is full, and it counts the whole table on every write, so they are cleared here.

    The table is found from the CACHES setting, Django's public configuration, not from the
    cache backend's internals. Redis expires its keys by itself, so there is nothing to do.
    """
    config = settings.CACHES["default"]
    if config["BACKEND"] != DATABASE_CACHE:
        return 0
    table = connection.ops.quote_name(config["LOCATION"])
    with connection.cursor() as cursor:
        cursor.execute(
            f"DELETE FROM {table} WHERE expires < %s",
            [connection.ops.adapt_datetimefield_value(now)],
        )
        return cursor.rowcount


def run_cleanup(now=None):
    """Delete data nobody needs any more. Returns how much of each kind was removed."""
    now = now or timezone.now()
    counts = {}

    counts["stale_matches"] = _deleted(stale_matches(now), Match)  # teams, turns and cards go too
    counts["finished_guest_matches"] = _deleted(
        Match.objects.filter(guest__isnull=False, status=S.FINISHED, finished_at__lt=now - FINISHED_GUEST_KEEP),
        Match,
    )
    # Their remaining matches go with them.
    counts["expired_guest_sessions"] = _deleted(GuestSession.objects.filter(expires_at__lt=now), GuestSession)

    # Jobs still queued for matches that are gone never need to run. Their logs are kept.
    counts["cancelled_jobs"] = (
        GenerationJob.objects.filter(status=JobStatus.PENDING)
        .exclude(match_id__in=Match.objects.values("id"))
        .update(status=JobStatus.CANCELLED, finished_at=now)
    )

    counts["old_jobs"] = _deleted(old_jobs(now), GenerationJob)

    # Every login and refresh adds a row to the token tables (what flushexpiredtokens does).
    counts["expired_login_tokens"] = _deleted(OutstandingToken.objects.filter(expires_at__lte=now), OutstandingToken)
    counts["expired_sign_in_counters"] = _deleted(FailureCounter.objects.filter(expires_at__lte=now), FailureCounter)
    counts["expired_rate_limit_rows"] = _delete_expired_cache_rows(now)

    return counts
