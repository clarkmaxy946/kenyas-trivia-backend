import random
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.conf import settings
from django.db import connections as db_connections
from django.db import transaction
from django.utils import timezone

from cards import store
from cards.service import accept_card, match_takes_cards

from . import breaker
from .model_client import ModelBusy, ModelUnavailable, close_connections, request_cards
from .models import GenerationJob, GenerationLog, JobStatus, LogOutcome

MAX_ATTEMPTS = 3  # per card
CARDS_PER_ROUND = 2
MAX_BACKOFF_SECONDS = 8


def stuck_after():
    """How long a running job may take before it is treated as left behind by a dead worker.

    The longest honest job asks for every card MAX_ATTEMPTS times and waits the full
    model timeout each time, so the limit stays well above that.
    """
    timeout = getattr(settings, "MODEL_TIMEOUT_SECONDS", 30)
    longest = timedelta(seconds=CARDS_PER_ROUND * MAX_ATTEMPTS * timeout)
    return max(timedelta(minutes=5), longest * 2)


def card_deadline():
    """How long a round may wait in the queue and run before it counts as failed.

    Without it a dead worker would leave the phone waiting for cards forever,
    because every poll keeps the match alive. The player can then retry.
    """
    timeout = getattr(settings, "MODEL_TIMEOUT_SECONDS", 30)
    longest = timedelta(seconds=CARDS_PER_ROUND * MAX_ATTEMPTS * timeout)
    return max(timedelta(minutes=2), longest + timedelta(minutes=1))


def _put_in_queue(match_id, round_number, statuses_to_reset):
    job, created = GenerationJob.objects.get_or_create(match_id=match_id, round_number=round_number)
    if not created and job.status in statuses_to_reset:
        job.status = JobStatus.PENDING
        job.queued_at = timezone.now()
        job.started_at = None
        job.finished_at = None
        job.save(update_fields=["status", "queued_at", "started_at", "finished_at"])
    return job


def fail_overdue_job(match_id, round_number):
    """Mark this round's job failed if it is still unfinished after card_deadline()."""
    GenerationJob.objects.filter(
        match_id=match_id,
        round_number=round_number,
        status__in=(JobStatus.PENDING, JobStatus.RUNNING),
        queued_at__lt=timezone.now() - card_deadline(),
    ).update(status=JobStatus.FAILED, finished_at=timezone.now())


def round_has_failed(match_id, round_number):
    """Did this round's job fail? A job still unfinished after card_deadline() is failed here.

    A round whose cards are all stored has not failed, even if they arrived after the deadline.
    """
    if store.round_is_ready(match_id, round_number):
        return False
    fail_overdue_job(match_id, round_number)
    return GenerationJob.objects.filter(match_id=match_id, round_number=round_number, status=JobStatus.FAILED).exists()


def queue_round(match_id, round_number):
    """Ask for the cards of one round. Safe to call again after a failure."""
    return _put_in_queue(match_id, round_number, (JobStatus.FAILED, JobStatus.CANCELLED))


def requeue_round(match_id, round_number):
    """Ask for a round's missing cards again, even if the job once succeeded
    (its cards may have expired). Cards already stored are kept."""
    return _put_in_queue(match_id, round_number, (JobStatus.FAILED, JobStatus.SUCCEEDED, JobStatus.CANCELLED))


def claim_next_job():
    """Take the oldest pending job and mark it running. Returns None if there is none."""
    with transaction.atomic():
        job = (
            GenerationJob.objects.select_for_update(skip_locked=True)
            .filter(status=JobStatus.PENDING)
            .order_by("created_at")
            .first()
        )
        if job is not None:
            job.status = JobStatus.RUNNING
            job.started_at = timezone.now()
            job.save(update_fields=["status", "started_at"])
        return job


def reset_stuck_jobs():
    """Put jobs that were running when a worker died back in the queue."""
    cutoff = timezone.now() - stuck_after()
    return GenerationJob.objects.filter(status=JobStatus.RUNNING, started_at__lt=cutoff).update(
        status=JobStatus.PENDING, started_at=None
    )


def release_job(job):
    """Put a job the worker was interrupted in the middle of straight back in the queue."""
    GenerationJob.objects.filter(pk=job.pk, status=JobStatus.RUNNING).update(status=JobStatus.PENDING, started_at=None)


def _match_still_needs_cards(match_id):
    """False for a finished, abandoned or deleted match, and for one left in setup too long."""
    return match_takes_cards(match_id)


def _log(job, position, attempt, outcome, problems=""):
    if isinstance(problems, list):
        problems = "; ".join(problems)
    GenerationLog.objects.create(job=job, position=position, attempt=attempt, outcome=outcome, problems=problems)


def _finish_job(job, status):
    """Record the outcome, unless the job was taken away meanwhile (failed by the deadline or
    requeued): then the newer state stands. The cards already stored are kept either way."""
    job.finished_at = timezone.now()
    GenerationJob.objects.filter(pk=job.pk, status=JobStatus.RUNNING).update(status=status, finished_at=job.finished_at)
    job.refresh_from_db(fields=["status", "finished_at"])
    return job


def _backoff(attempt):
    """Seconds to wait before attempt `attempt + 1` after a service failure: exponential,
    with full jitter, so several workers do not hit a recovering service in step."""
    base = getattr(settings, "MODEL_RETRY_BACKOFF_SECONDS", 0.5)
    return random.uniform(0, min(base * 2 ** (attempt - 1), MAX_BACKOFF_SECONDS)) if base else 0


def busy_limit():
    """Seconds a card may go on waiting for a busy model service.

    It leaves time for one full request within MAX_ATTEMPTS timeouts. Even a card that waits this
    long and then has every attempt time out ends well before stuck_after().
    """
    return (MAX_ATTEMPTS - 1) * getattr(settings, "MODEL_TIMEOUT_SECONDS", 30)


class _MatchGone(Exception):
    """The match ended while its cards were being made."""


def _fill(job, position):
    """Ask for one card until it is accepted or out of tries. Returns whether it was accepted.

    A card the checks rejected is asked for again at once: the service did not fail. A
    service failure waits a little first (_backoff), and one that waiting cannot fix (a wrong
    token, a wrong address) stops at once. While the breaker is open nothing is called.

    A busy service has not failed: the card waits its turn, for up to busy_limit(), without
    using up a try or counting against the breaker.
    """
    match_id = job.match_id
    busy_until = time.monotonic() + busy_limit()
    attempt, asked = 1, False
    while attempt <= MAX_ATTEMPTS:
        if asked and not _match_still_needs_cards(match_id):
            raise _MatchGone()
        asked = True
        if not breaker.allow_call():
            _log(
                job,
                position,
                attempt,
                LogOutcome.MODEL_ERROR,
                "the model service keeps failing, so calls to it are paused for a moment",
            )
            return False
        try:
            cards = request_cards(1, lobby_id=str(match_id))
        except ModelBusy as exc:
            if time.monotonic() < busy_until:
                breaker.release_trial()
                time.sleep(exc.retry_after + random.uniform(0, 0.5))  # so waiting cards do not ask in step
                continue
            breaker.record_failure()  # busy for this long without a break: something is wrong with it
            _log(job, position, attempt, LogOutcome.MODEL_ERROR, f"{exc} Gave up after {busy_limit()} s.")
            return False
        except ModelUnavailable as exc:
            breaker.record_failure()
            _log(job, position, attempt, LogOutcome.MODEL_ERROR, str(exc))
            if not exc.retryable:
                return False
            if attempt < MAX_ATTEMPTS:
                time.sleep(_backoff(attempt))
            attempt += 1
            continue
        breaker.record_success()
        problems = (
            accept_card(match_id, job.round_number, position, cards[0]) if cards else ["the model returned no card"]
        )
        _log(job, position, attempt, LogOutcome.REJECTED if problems else LogOutcome.ACCEPTED, problems)
        if not problems:
            return True
        attempt += 1
    return False


def _fill_in_thread(job, position):
    try:
        return _fill(job, position)
    finally:
        close_connections()  # this thread's kept-alive connection to the model service
        db_connections.close_all()  # and its own database connection


def run_job(job):
    """Generate the missing cards of a round.

    Each card is asked for on its own and gets up to MAX_ATTEMPTS tries, so one failed
    request never throws away a good card. Cards that were already accepted are never
    regenerated. A job for a match that is over (or gone) is cancelled instead of calling
    the model. With MODEL_PARALLEL_REQUESTS of 2 (the model service serves two at once,
    its MAX_CONCURRENT), both cards of a round are asked for at the same time.
    """
    match_id = job.match_id
    if not _match_still_needs_cards(match_id):
        return _finish_job(job, JobStatus.CANCELLED)

    missing = [p for p in range(1, CARDS_PER_ROUND + 1) if store.get_card(match_id, job.round_number, p) is None]
    parallel = min(len(missing), getattr(settings, "MODEL_PARALLEL_REQUESTS", 1))
    try:
        if parallel > 1:
            with ThreadPoolExecutor(max_workers=parallel) as pool:
                accepted = list(pool.map(lambda p: _fill_in_thread(job, p), missing))
        else:
            # The other card is still tried when one fails, so a retry has less to redo.
            accepted = [_fill(job, p) for p in missing]
    except _MatchGone:
        return _finish_job(job, JobStatus.CANCELLED)  # the match ended while we were working

    return _finish_job(job, JobStatus.SUCCEEDED if all(accepted) else JobStatus.FAILED)
