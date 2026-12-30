from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from cards import store
from matches.models import Match, MatchStatus
from users.models import GuestSession

from .jobs import (
    card_deadline,
    claim_next_job,
    queue_round,
    release_job,
    requeue_round,
    reset_stuck_jobs,
    round_has_failed,
    run_job,
)
from .model_client import ModelBusy, ModelUnavailable
from .models import GenerationJob, GenerationLog, JobStatus

HINT = "A short hint that is long enough to pass."


def good_card(prefix):
    return [{"word": f"Word {prefix}{i}", "alias": f"clue{prefix}{i}", "hint": HINT} for i in range(10)]


def bad_card(prefix):
    card = good_card(prefix)
    card[0]["hint"] = ""
    return card


def one(card):
    """What request_cards(1) returns: a list holding one card."""
    return [card]


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    # One card after the other, so the fake answers below go to the cards in order; no pauses
    # between tries, and no breaker (BreakerTests covers it).
    MODEL_PARALLEL_REQUESTS=1,
    MODEL_RETRY_BACKOFF_SECONDS=0,
    MODEL_BREAKER_FAILURES=1000,
)
class RunJobTests(TestCase):
    def setUp(self):
        cache.clear()
        self.match = Match.objects.create(guest=GuestSession.objects.create())
        self.match_id = self.match.id

    def run_with(self, results):
        queue_round(self.match_id, 1)
        job = claim_next_job()
        with patch("generations.jobs.request_cards", side_effect=results) as fake:
            run_job(job)
        job.refresh_from_db()
        return job, fake

    def test_a_good_pair_succeeds_and_the_round_is_ready(self):
        job, fake = self.run_with([one(good_card("a")), one(good_card("b"))])
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertTrue(store.round_is_ready(self.match_id, 1))
        self.assertEqual(fake.call_count, 2)
        self.assertTrue(all(call.args == (1,) for call in fake.call_args_list))  # one card per request

    def test_the_match_id_is_sent_as_the_lobby_id(self):
        _, fake = self.run_with([one(good_card("a")), one(good_card("b"))])
        self.assertEqual(fake.call_args.kwargs, {"lobby_id": str(self.match_id)})

    def test_a_bad_card_is_asked_for_again_on_its_own(self):
        job, fake = self.run_with([one(good_card("a")), one(bad_card("b")), one(good_card("c"))])
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(fake.call_count, 3)

    def test_a_failed_request_does_not_throw_away_the_other_card(self):
        job, _ = self.run_with([one(good_card("a")), ModelUnavailable("timeout"), one(good_card("b"))])
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(store.get_card(self.match_id, 1, 1)[0]["word"], "Word a0")

    def test_a_model_that_is_always_down_fails_after_three_tries_per_card(self):
        job, fake = self.run_with([ModelUnavailable("down")] * 6)
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(fake.call_count, 6)
        self.assertEqual(GenerationLog.objects.filter(job=job).count(), 6)

    def test_a_card_that_keeps_failing_fails_the_job_but_keeps_the_good_card(self):
        job, _ = self.run_with([one(good_card("a")), one(bad_card("b")), one(bad_card("c")), one(bad_card("d"))])
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertIsNotNone(store.get_card(self.match_id, 1, 1))
        self.assertIsNone(store.get_card(self.match_id, 1, 2))

    def test_the_second_card_is_still_tried_when_the_first_one_fails(self):
        job, _ = self.run_with([ModelUnavailable("down")] * 3 + [one(good_card("b"))])
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertIsNone(store.get_card(self.match_id, 1, 1))
        self.assertIsNotNone(store.get_card(self.match_id, 1, 2))

    def test_trying_again_only_regenerates_what_is_missing(self):
        self.run_with([one(good_card("a")), one(bad_card("b")), one(bad_card("c")), one(bad_card("d"))])
        queue_round(self.match_id, 1)  # "Try again"
        job = claim_next_job()
        with patch("generations.jobs.request_cards", side_effect=[one(good_card("e"))]) as fake:
            run_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(fake.call_count, 1)
        self.assertTrue(store.round_is_ready(self.match_id, 1))

    def test_a_word_from_an_earlier_card_of_the_match_is_refused(self):
        repeat = good_card("b")
        repeat[0]["word"] = "Word a3"
        job, fake = self.run_with([one(good_card("a")), one(repeat), one(good_card("c"))])
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(fake.call_count, 3)

    def test_a_job_for_a_finished_match_is_cancelled_without_calling_the_model(self):
        Match.objects.filter(pk=self.match_id).update(status=MatchStatus.FINISHED)
        job, fake = self.run_with([])
        self.assertEqual(job.status, JobStatus.CANCELLED)
        self.assertEqual(fake.call_count, 0)

    def test_a_job_for_a_setup_left_idle_past_the_timeout_is_cancelled(self):
        # Nobody has called the match since it was created: the player has gone.
        Match.objects.filter(pk=self.match_id).update(last_seen=timezone.now() - timedelta(minutes=30))
        job, fake = self.run_with([])
        self.assertEqual(job.status, JobStatus.CANCELLED)
        self.assertEqual(fake.call_count, 0)
        self.assertEqual(Match.objects.get(pk=self.match_id).status, MatchStatus.ABANDONED)

    def test_a_late_card_for_a_setup_left_idle_is_refused(self):
        from cards.service import accept_card

        Match.objects.filter(pk=self.match_id).update(last_seen=timezone.now() - timedelta(minutes=30))
        self.assertTrue(accept_card(self.match_id, 1, 1, good_card("a")))
        self.assertIsNone(store.get_card(self.match_id, 1, 1))

    def test_a_job_for_a_deleted_match_is_cancelled(self):
        Match.objects.filter(pk=self.match_id).delete()
        job, fake = self.run_with([])
        self.assertEqual(job.status, JobStatus.CANCELLED)
        self.assertEqual(fake.call_count, 0)


class QueueTests(TestCase):
    def setUp(self):
        self.match_id = Match.objects.create(guest=GuestSession.objects.create()).id

    def test_queue_round_does_not_redo_a_succeeded_round_but_requeue_does(self):
        job = queue_round(self.match_id, 1)
        GenerationJob.objects.filter(pk=job.pk).update(status=JobStatus.SUCCEEDED)
        self.assertEqual(queue_round(self.match_id, 1).status, JobStatus.SUCCEEDED)
        self.assertEqual(requeue_round(self.match_id, 1).status, JobStatus.PENDING)

    def test_a_long_stuck_job_goes_back_in_the_queue(self):
        job = queue_round(self.match_id, 1)
        claim_next_job()
        GenerationJob.objects.filter(pk=job.pk).update(started_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(reset_stuck_jobs(), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.PENDING)

    def test_a_job_that_just_started_is_not_reset(self):
        queue_round(self.match_id, 1)
        claim_next_job()
        self.assertEqual(reset_stuck_jobs(), 0)

    def test_an_interrupted_job_is_released_at_once(self):
        queue_round(self.match_id, 1)
        job = claim_next_job()
        release_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.PENDING)


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    MODEL_PARALLEL_REQUESTS=1,  # the fake answers below are handed out in order
)
class WorkerCommandTests(TransactionTestCase):
    """No wrapping transaction, as for the real worker: it checks its database connection each loop."""

    def setUp(self):
        cache.clear()
        self.match_id = Match.objects.create(guest=GuestSession.objects.create()).id

    def test_once_runs_the_waiting_jobs(self):
        queue_round(self.match_id, 1)
        with patch("generations.jobs.request_cards", side_effect=[one(good_card("a")), one(good_card("b"))]):
            call_command("run_generation_worker", "--once", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(GenerationJob.objects.get(match_id=self.match_id).status, JobStatus.SUCCEEDED)

    def test_a_crashing_job_is_marked_failed_and_the_worker_carries_on(self):
        queue_round(self.match_id, 1)
        queue_round(self.match_id, 2)
        errors = StringIO()
        answers = [RuntimeError("bug")] + [one(good_card(c)) for c in "ab"]
        with (
            patch("generations.jobs.request_cards", side_effect=answers),
            patch("generations.management.commands.run_generation_worker.time.sleep"),
        ):
            call_command("run_generation_worker", "--once", stdout=StringIO(), stderr=errors)
        statuses = dict(GenerationJob.objects.values_list("round_number", "status"))
        self.assertEqual(statuses, {1: JobStatus.FAILED, 2: JobStatus.SUCCEEDED})
        self.assertIn("bug", errors.getvalue())


@override_settings(MODEL_PARALLEL_REQUESTS=1)  # threads cannot see this test's transaction
class DeadlineTests(TestCase):
    def setUp(self):
        self.match = Match.objects.create(guest=GuestSession.objects.create())

    def test_a_round_stuck_past_its_deadline_counts_as_failed(self):
        job = queue_round(self.match.id, 1)
        self.assertFalse(round_has_failed(self.match.id, 1))
        past_deadline = timezone.now() - card_deadline() - timedelta(seconds=1)
        GenerationJob.objects.filter(pk=job.pk).update(queued_at=past_deadline)
        self.assertTrue(round_has_failed(self.match.id, 1))

    def test_requeueing_restarts_the_deadline(self):
        job = queue_round(self.match.id, 1)
        GenerationJob.objects.filter(pk=job.pk).update(queued_at=timezone.now() - timedelta(hours=1))
        round_has_failed(self.match.id, 1)
        requeue_round(self.match.id, 1)
        self.assertFalse(round_has_failed(self.match.id, 1))

    def test_a_worker_finishing_late_does_not_undo_the_deadline(self):
        queue_round(self.match.id, 1)
        job = claim_next_job()
        GenerationJob.objects.filter(pk=job.pk).update(queued_at=timezone.now() - timedelta(hours=1))
        round_has_failed(self.match.id, 1)
        with patch("generations.jobs.request_cards", side_effect=[one(good_card("a")), one(good_card("b"))]):
            run_job(job)
        self.assertEqual(GenerationJob.objects.get(pk=job.pk).status, JobStatus.FAILED)
        self.assertTrue(store.round_is_ready(self.match.id, 1))  # the cards are kept for a retry

    def test_a_match_that_ends_during_the_job_stops_the_model_calls(self):
        queue_round(self.match.id, 1)
        job = claim_next_job()

        def first_fails_then_match_ends(*args, **kwargs):
            Match.objects.filter(pk=self.match.id).update(status="abandoned")
            raise ModelUnavailable("down")

        with patch("generations.jobs.request_cards", side_effect=first_fails_then_match_ends) as fake:
            run_job(job)
        self.assertEqual(fake.call_count, 1)
        self.assertEqual(GenerationJob.objects.get(pk=job.pk).status, JobStatus.CANCELLED)


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    MODEL_PARALLEL_REQUESTS=1,
    MODEL_RETRY_BACKOFF_SECONDS=0,
    MODEL_BREAKER_FAILURES=3,
    MODEL_BREAKER_COOLDOWN_SECONDS=30,
)
class BreakerTests(TestCase):
    """Phase 8: a dead model service makes jobs fail fast instead of holding the worker."""

    def setUp(self):
        cache.clear()

    def run_new_job(self, answers):
        match_id = Match.objects.create(guest=GuestSession.objects.create()).id
        queue_round(match_id, 1)
        job = claim_next_job()
        with patch("generations.jobs.request_cards", side_effect=answers) as fake:
            run_job(job)
        job.refresh_from_db()
        return job, fake

    def test_the_breaker_opens_and_nothing_is_called_until_the_cool_down_ends(self):
        from . import breaker

        down = [ModelUnavailable("refused")] * 10
        job, fake = self.run_new_job(down)
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(fake.call_count, 3)  # 3 failures in a row: the breaker opened
        self.assertTrue(breaker.is_open())

        job, fake = self.run_new_job(down)  # the next match's job fails at once
        self.assertEqual((job.status, fake.call_count), (JobStatus.FAILED, 0))

        later = breaker.time.time() + 31
        with patch("generations.breaker.time.time", return_value=later):
            job, fake = self.run_new_job([one(good_card("a")), one(good_card("b"))])
        self.assertEqual((job.status, fake.call_count), (JobStatus.SUCCEEDED, 2))  # trial call, then closed
        self.assertFalse(breaker.is_open())

    def test_a_rejected_card_does_not_count_against_the_service(self):
        job, fake = self.run_new_job([one(bad_card("a"))] * 3 + [one(good_card("b"))])
        self.assertEqual(fake.call_count, 4)
        self.assertFalse(GenerationLog.objects.filter(job=job, outcome="model_error").exists())

    def test_an_answer_that_waiting_cannot_fix_is_not_retried(self):
        wrong_token = ModelUnavailable("The model server answered with HTTP 401.", retryable=False)
        job, fake = self.run_new_job([wrong_token, wrong_token])
        self.assertEqual((job.status, fake.call_count), (JobStatus.FAILED, 2))  # one try per card

    def test_a_busy_service_is_waited_for_and_is_not_a_failure(self):
        from . import breaker

        busy = ModelBusy("busy", retry_after=1)
        with patch("generations.jobs.time.sleep") as sleep:
            # Twice as many busy answers as the breaker's limit, and more than a card's tries.
            job, fake = self.run_new_job([busy] * 6 + [one(good_card("a")), busy, one(good_card("b"))])
        self.assertEqual((job.status, fake.call_count), (JobStatus.SUCCEEDED, 9))
        self.assertFalse(breaker.is_open())
        self.assertFalse(GenerationLog.objects.filter(job=job, outcome="model_error").exists())
        waits = [c.args[0] for c in sleep.call_args_list]
        self.assertEqual(len(waits), 7)
        self.assertTrue(all(1 <= w <= 1.5 for w in waits), waits)  # what Retry-After asked for, and a little more

    @override_settings(MODEL_TIMEOUT_SECONDS=0)  # no time left to wait
    def test_a_service_that_stays_busy_too_long_counts_as_one_failure(self):
        from . import breaker

        job, fake = self.run_new_job([ModelBusy("busy", retry_after=1)] * 2)
        self.assertEqual((job.status, fake.call_count), (JobStatus.FAILED, 2))  # one ask per card
        self.assertEqual(cache.get(breaker.FAILURES_KEY), 2)

    def test_a_busy_answer_to_the_trial_call_leaves_room_for_another(self):
        from . import breaker

        self.run_new_job([ModelUnavailable("refused")] * 3)
        self.assertTrue(breaker.is_open())
        later = breaker.time.time() + 31
        with patch("generations.breaker.time.time", return_value=later), patch("generations.jobs.time.sleep"):
            answers = [ModelBusy("busy", retry_after=1), one(good_card("a")), one(good_card("b"))]
            job, fake = self.run_new_job(answers)
        self.assertEqual((job.status, fake.call_count), (JobStatus.SUCCEEDED, 3))
        self.assertFalse(breaker.is_open())

    def test_a_match_that_ends_while_its_card_waits_stops_asking(self):
        def busy_and_the_match_ends(*args, **kwargs):
            Match.objects.update(status="abandoned")
            raise ModelBusy("busy", retry_after=1)

        with patch("generations.jobs.time.sleep"):
            job, fake = self.run_new_job(busy_and_the_match_ends)
        self.assertEqual((job.status, fake.call_count), (JobStatus.CANCELLED, 1))

    @override_settings(MODEL_RETRY_BACKOFF_SECONDS=0.5, MODEL_BREAKER_FAILURES=1000)
    def test_retries_after_a_service_failure_back_off_with_jitter(self):
        with patch("generations.jobs.time.sleep") as sleep:
            self.run_new_job([ModelUnavailable("timeout")] * 2 + [one(good_card("a")), one(good_card("b"))])
        waits = [c.args[0] for c in sleep.call_args_list]
        self.assertEqual(len(waits), 2)
        self.assertTrue(0 <= waits[0] <= 0.5 and 0 <= waits[1] <= 1.0, waits)


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    MODEL_PARALLEL_REQUESTS=2,
)
class ParallelCardTests(TransactionTestCase):
    def test_both_cards_of_a_round_are_asked_for_at_once(self):
        import itertools
        import time as clock

        names = itertools.count()

        def slow_card(count, lobby_id=None):
            clock.sleep(0.4)  # a model call
            return [good_card(f"p{next(names)}")]

        match_id = Match.objects.create(guest=GuestSession.objects.create()).id
        queue_round(match_id, 1)
        job = claim_next_job()
        started = clock.monotonic()
        with patch("generations.jobs.request_cards", side_effect=slow_card):
            run_job(job)
        elapsed = clock.monotonic() - started
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertTrue(store.round_is_ready(match_id, 1))
        self.assertLess(elapsed, 0.75)  # one after the other would take 0.8 s or more
