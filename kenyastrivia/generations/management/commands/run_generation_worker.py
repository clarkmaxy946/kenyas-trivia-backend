import logging
import time

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.utils import timezone

from generations import breaker
from generations.jobs import claim_next_job, release_job, reset_stuck_jobs, run_job
from generations.models import GenerationJob, JobStatus
from kenyastrivia.health import WORKER_HEARTBEAT_KEY
from matches.cleanup import run_cleanup

IDLE_SLEEP_SECONDS = 1
ERROR_SLEEP_SECONDS = 5
RESET_EVERY_SECONDS = 60
HEARTBEAT_EVERY_SECONDS = 30
SLOW_QUEUE_SECONDS = 60  # a job waiting longer than this is reported

log = logging.getLogger("generations.worker")


class Command(BaseCommand):
    help = "Runs card-generation jobs from the queue."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run the waiting jobs, then stop.")
        parser.add_argument(
            "--cleanup-every",
            type=int,
            default=600,
            metavar="SECONDS",
            help="Run the cleanup_old_data housekeeping this often (default 600; 0 turns it off).",
        )

    def handle(self, *args, **options):
        self.stdout.write("Generation worker started. Press Ctrl+C to stop.")
        next_reset = 0.0
        next_cleanup = 0.0
        next_heartbeat = 0.0
        cleanup_every = 0 if options["once"] else options["cleanup_every"]
        job = None
        try:
            while True:
                job = None
                try:
                    # Drop a connection the database has closed (e.g. after a restart).
                    close_old_connections()
                    if time.monotonic() >= next_heartbeat:
                        next_heartbeat = time.monotonic() + HEARTBEAT_EVERY_SECONDS
                        self._heartbeat()
                    if time.monotonic() >= next_reset:
                        reset_stuck_jobs()
                        next_reset = time.monotonic() + RESET_EVERY_SECONDS
                    if cleanup_every > 0 and time.monotonic() >= next_cleanup:
                        next_cleanup = time.monotonic() + cleanup_every
                        self._clean_up()

                    job = claim_next_job()
                    if job is None:
                        if options["once"]:
                            break
                        time.sleep(IDLE_SLEEP_SECONDS)
                        continue

                    run_job(job)
                    self.stdout.write(f"Job {job.id}: {job.status}")
                except Exception as exc:  # neither a bug nor a lost database may kill the worker
                    self.stderr.write(f"Worker error{f' in job {job.id}' if job else ''}: {exc!r}")
                    if job is not None:
                        self._mark_failed(job)
                    elif options["once"]:
                        raise CommandError("The job queue could not be read.") from exc
                    time.sleep(ERROR_SLEEP_SECONDS)
        except KeyboardInterrupt:
            if job is not None:
                release_job(job)  # back in the queue at once, not after the stuck-job delay
            self.stdout.write("Worker stopped.")

    def _heartbeat(self):
        """Tell /health/ the worker is alive, and report a queue that is backing up."""
        cache.set(WORKER_HEARTBEAT_KEY, time.time(), timeout=10 * HEARTBEAT_EVERY_SECONDS)
        pending = GenerationJob.objects.filter(status=JobStatus.PENDING)
        oldest = pending.order_by("created_at").values_list("queued_at", flat=True).first()
        waited = (timezone.now() - oldest).total_seconds() if oldest else 0
        if waited > SLOW_QUEUE_SECONDS:
            log.warning(
                "Card queue backing up: %d jobs pending, the oldest for %d s%s.",
                pending.count(),
                waited,
                " (model service breaker open)" if breaker.is_open() else "",
            )

    def _clean_up(self):
        removed = {name: n for name, n in run_cleanup().items() if n}
        if removed:
            self.stdout.write("Cleanup: " + ", ".join(f"{name} {n}" for name, n in removed.items()))

    def _mark_failed(self, job):
        try:
            close_old_connections()
            GenerationJob.objects.filter(pk=job.pk, status=JobStatus.RUNNING).update(
                status=JobStatus.FAILED, finished_at=timezone.now()
            )
        except Exception as exc:
            # The database is unreachable; reset_stuck_jobs() requeues the job later.
            self.stderr.write(f"Could not mark job {job.id} as failed: {exc!r}")
