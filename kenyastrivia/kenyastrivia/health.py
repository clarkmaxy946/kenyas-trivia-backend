"""GET /health/: is this process able to serve? Used by docker-compose and by the host.

200 when the database and the cache answer, 503 otherwise. It also reports the card
queue and when the worker last checked in, so a stuck worker is visible.

Only callers on the same machine get an answer: docker-compose's check runs inside the API
container against localhost, and on the laptop you call it from the laptop. Anyone else gets a
bare 404 and costs no query (v5 analysis, issue 11). The address is the one that really
connected (REMOTE_ADDR), never X-Forwarded-For, which a client can write. Behind Caddy that
address is Caddy's, which is why Caddy also refuses the path (deploy/Caddyfile).
"""

import ipaddress
import time

from django.core.cache import cache
from django.db import connection
from django.http import HttpResponseNotFound, JsonResponse
from django.utils import timezone

WORKER_HEARTBEAT_KEY = "worker:heartbeat"


def _from_this_machine(request):
    try:
        return ipaddress.ip_address(request.META.get("REMOTE_ADDR", "")).is_loopback
    except ValueError:
        return False


def health(request):
    if not _from_this_machine(request):
        return HttpResponseNotFound()
    checks = {}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        checks["database"] = "ok"
    except Exception as exc:  # report it, never crash the probe
        checks["database"] = f"error: {exc.__class__.__name__}"
    try:
        cache.get(WORKER_HEARTBEAT_KEY)  # a read reaches the cache (and fails if it cannot); no write
        checks["cache"] = "ok"
    except Exception as exc:
        checks["cache"] = f"error: {exc.__class__.__name__}"

    body = {"status": "ok" if all(v == "ok" for v in checks.values()) else "error", **checks}
    if checks["database"] == "ok":
        from generations.models import GenerationJob, JobStatus

        oldest = (
            GenerationJob.objects.filter(status=JobStatus.PENDING)
            .order_by("created_at")
            .values_list("queued_at", flat=True)
            .first()
        )
        body["pending_jobs"] = GenerationJob.objects.filter(status=JobStatus.PENDING).count()
        body["oldest_pending_seconds"] = round((timezone.now() - oldest).total_seconds()) if oldest else 0
    if checks["cache"] == "ok":
        beat = cache.get(WORKER_HEARTBEAT_KEY)
        body["worker_last_seen_seconds"] = round(time.time() - beat) if beat else None
    return JsonResponse(body, status=200 if body["status"] == "ok" else 503)
