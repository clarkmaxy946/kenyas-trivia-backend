from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from cards import store
from generations.models import GenerationJob, JobStatus
from kenyastrivia.errors import ApiError
from users.authentication import GuestPrincipal
from users.models import GuestSession, User

from . import services
from .models import Match, Turn

HINT = "A short hint that is long enough to pass."


def make_card(prefix):
    return [{"word": f"Word {prefix}{i}", "alias": f"clue{prefix}{i}", "hint": HINT} for i in range(10)]


def give_cards(match_id, round_number):
    store.put_card(match_id, round_number, 1, make_card(f"r{round_number}a"))
    store.put_card(match_id, round_number, 2, make_card(f"r{round_number}b"))


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class ServiceTests(TestCase):
    def setUp(self):
        cache.clear()
        self.player = GuestPrincipal(GuestSession.objects.create())

    # ----- helpers -----

    def new_match(self, rounds=(1,), names=("Simba", "Chui")):
        match_id = services.create_match(self.player)["id"]
        for round_number in rounds:
            give_cards(match_id, round_number)
        services.submit_team_names(self.player, match_id, list(names))
        return match_id

    def results(self, done_count):
        return [{"done": i < done_count, "alias_used": False} for i in range(10)]

    def submit(self, match_id, turn_id, done_count, early=False, attempt=1):
        return services.submit_turn(
            self.player,
            match_id,
            turn_id,
            {"results": self.results(done_count), "attempt": attempt, "early_finish": early},
        )

    def play(self, match_id, done_count, early=False):
        started = services.start_turn(self.player, match_id)
        return self.submit(match_id, started["turn"]["id"], done_count, early)

    # ----- setup -----

    def test_create_match_queues_round_one(self):
        payload = services.create_match(self.player)
        self.assertEqual(payload["status"], "setting_up")
        job = GenerationJob.objects.get(match_id=payload["id"], round_number=1)
        self.assertEqual(job.status, JobStatus.PENDING)

    def test_names_before_the_cards_are_ready_wait_in_order(self):
        match_id = services.create_match(self.player)["id"]
        payload = services.submit_team_names(self.player, match_id, ["Simba", "Chui"])
        self.assertEqual(payload["status"], "waiting_for_cards")
        self.assertEqual([t["name"] for t in payload["teams"]], ["Simba", "Chui"])

    def test_names_when_the_cards_are_ready_start_the_match(self):
        match_id = self.new_match()
        self.assertEqual(services.get_status(self.player, match_id)["status"], "in_progress")

    def test_a_waiting_match_starts_when_the_cards_arrive(self):
        match_id = services.create_match(self.player)["id"]
        services.submit_team_names(self.player, match_id, ["Simba", "Chui"])
        give_cards(match_id, 1)
        self.assertEqual(services.get_status(self.player, match_id)["status"], "in_progress")

    def test_bad_team_names_are_refused(self):
        match_id = services.create_match(self.player)["id"]
        with self.assertRaises(ApiError) as same:
            services.submit_team_names(self.player, match_id, ["Simba", "simba"])
        self.assertEqual(same.exception.error_code, "team_names_same")
        with self.assertRaises(ApiError) as blank:
            services.submit_team_names(self.player, match_id, ["Simba", "  "])
        self.assertEqual(blank.exception.error_code, "team_name_missing")

    def test_failed_generation_means_setup_failed(self):
        match_id = services.create_match(self.player)["id"]
        GenerationJob.objects.filter(match_id=match_id, round_number=1).update(status=JobStatus.FAILED)
        self.assertEqual(services.get_status(self.player, match_id)["status"], "setup_failed")
        with self.assertRaises(ApiError) as caught:
            services.submit_team_names(self.player, match_id, ["Simba", "Chui"])
        self.assertEqual(caught.exception.error_code, "setup_failed")

    def test_retry_after_a_failure_keeps_the_names(self):
        match_id = services.create_match(self.player)["id"]
        services.submit_team_names(self.player, match_id, ["Simba", "Chui"])
        GenerationJob.objects.filter(match_id=match_id, round_number=1).update(status=JobStatus.FAILED)
        self.assertEqual(services.get_status(self.player, match_id)["status"], "setup_failed")

        payload = services.retry(self.player, match_id)
        self.assertEqual(payload["status"], "waiting_for_cards")
        self.assertEqual(len(payload["teams"]), 2)
        self.assertEqual(GenerationJob.objects.get(match_id=match_id, round_number=1).status, JobStatus.PENDING)

    def test_other_players_cannot_see_a_match(self):
        match_id = services.create_match(self.player)["id"]
        stranger = GuestPrincipal(GuestSession.objects.create())
        with self.assertRaises(ApiError) as caught:
            services.get_status(stranger, match_id)
        self.assertEqual(caught.exception.error_code, "match_not_found")

    def test_an_abandoned_setup_expires(self):
        match_id = services.create_match(self.player)["id"]
        Match.objects.filter(pk=match_id).update(last_seen=timezone.now() - timedelta(minutes=2))
        self.assertEqual(services.get_status(self.player, match_id)["status"], "abandoned")
        with self.assertRaises(ApiError) as caught:
            services.retry(self.player, match_id)
        self.assertEqual(caught.exception.error_code, "setup_expired")

    # ----- playing -----

    def test_a_full_match_has_a_winner(self):
        match_id = self.new_match(rounds=(1, 2))
        first = self.play(match_id, 10, early=True)
        self.assertEqual(first["turn"]["points"], 150)
        self.play(match_id, 6)
        self.play(match_id, 7)
        last = self.play(match_id, 5)
        match = last["match"]
        self.assertEqual(match["status"], "finished")
        self.assertEqual([t["score"] for t in match["teams"]], [220, 110])
        self.assertEqual(match["result"], {"is_draw": False, "winner_position": 1, "reason": "decided"})

    def test_level_after_two_rounds_goes_to_a_tiebreaker_then_a_draw(self):
        match_id = self.new_match(rounds=(1, 2, 3))
        for _ in range(3):
            self.play(match_id, 5)
        after_round_two = self.play(match_id, 5)["match"]
        self.assertEqual(after_round_two["status"], "in_progress")
        self.assertEqual(after_round_two["next"]["round_number"], 3)
        self.play(match_id, 5)
        final = self.play(match_id, 5)["match"]
        self.assertEqual(final["status"], "finished")
        self.assertEqual(final["result"], {"is_draw": True, "winner_position": None, "reason": "draw"})

    def test_tiebreaker_cards_that_fail_end_in_a_draw_and_say_why(self):
        match_id = self.new_match(rounds=(1, 2))
        for _ in range(4):
            self.play(match_id, 5)
        GenerationJob.objects.filter(match_id=match_id, round_number=3).update(status=JobStatus.FAILED)
        status = services.get_status(self.player, match_id)
        self.assertEqual(status["status"], "finished")
        # Issue 19: the app can tell the players their tie stood because no cards could be made.
        self.assertEqual(
            status["result"], {"is_draw": True, "winner_position": None, "reason": "tiebreaker_cards_failed"}
        )

    def test_tiebreaker_cards_are_only_asked_for_when_round_two_ends_level(self):
        decided = self.new_match(rounds=(1, 2))
        for done in (5, 5, 5):
            self.play(decided, done)
        self.assertFalse(GenerationJob.objects.filter(match_id=decided, round_number=3).exists())
        self.play(decided, 6)  # not level: no tiebreaker, no model calls for it
        self.assertFalse(GenerationJob.objects.filter(match_id=decided, round_number=3).exists())

        level = self.new_match(rounds=(1, 2), names=("Ndovu", "Kifaru"))
        for _ in range(4):
            last = self.play(level, 5)
        self.assertEqual(last["match"]["next"]["round_number"], 3)
        self.assertFalse(last["match"]["cards_ready"])
        job = GenerationJob.objects.get(match_id=level, round_number=3)
        self.assertEqual(job.status, JobStatus.PENDING)

    def test_starting_a_second_turn_is_refused(self):
        match_id = self.new_match()
        services.start_turn(self.player, match_id)
        with self.assertRaises(ApiError) as caught:
            services.start_turn(self.player, match_id)
        self.assertEqual(caught.exception.error_code, "turn_already_open")

    def test_submitting_twice_scores_once(self):
        match_id = self.new_match()
        started = services.start_turn(self.player, match_id)
        first = self.submit(match_id, started["turn"]["id"], 6)
        second = self.submit(match_id, started["turn"]["id"], 6, attempt=2)
        self.assertEqual(first["turn"]["points"], 60)
        self.assertEqual(second["turn"]["points"], 60)
        self.assertEqual(second["match"]["teams"][0]["score"], 60)

    def test_late_first_attempt_abandons_the_turn(self):
        match_id = self.new_match()
        started = services.start_turn(self.player, match_id)
        turn_id = started["turn"]["id"]
        Turn.objects.filter(pk=turn_id).update(started_at=timezone.now() - timedelta(seconds=70))
        with self.assertRaises(ApiError) as caught:
            self.submit(match_id, turn_id, 6, attempt=1)
        self.assertEqual(caught.exception.error_code, "turn_time_expired")
        self.assertEqual(Turn.objects.get(pk=turn_id).status, "abandoned")

    def test_retry_within_two_minutes_is_accepted(self):
        match_id = self.new_match()
        started = services.start_turn(self.player, match_id)
        turn_id = started["turn"]["id"]
        Turn.objects.filter(pk=turn_id).update(started_at=timezone.now() - timedelta(seconds=70))
        payload = self.submit(match_id, turn_id, 6, attempt=2)
        self.assertEqual(payload["turn"]["status"], "submitted")
        self.assertEqual(payload["turn"]["points"], 60)

    def test_decision_0003_the_phones_attempt_number_is_trusted(self):
        """docs/adr/0003: the server believes the phone when it says a submission is a retry.

        A first submission at 110 s that claims to be attempt 2 still scores. This pins the
        decision, so changing it (for a leaderboard, say) has to be done on purpose.
        """
        match_id = self.new_match()
        turn_id = services.start_turn(self.player, match_id)["turn"]["id"]
        Turn.objects.filter(pk=turn_id).update(started_at=timezone.now() - timedelta(seconds=110))
        payload = self.submit(match_id, turn_id, 6, attempt=2)
        self.assertEqual((payload["turn"]["status"], payload["turn"]["points"]), ("submitted", 60))

    def test_setup_polls_fast_only_while_the_cards_are_awaited(self):
        match_id = services.create_match(self.player)["id"]
        self.assertEqual(services.get_status(self.player, match_id)["poll_after_ms"], 1500)
        give_cards(match_id, 1)  # the cards are made; the players are still typing team names
        self.assertEqual(services.get_status(self.player, match_id)["poll_after_ms"], 3000)

    def test_a_quiet_poll_needs_no_lock_but_a_due_change_is_still_made(self):
        match_id = self.new_match()
        services.start_turn(self.player, match_id)
        quiet = services.get_status(self.player, match_id)
        self.assertIsNotNone(quiet["open_turn"])
        self.assertEqual(quiet["poll_after_ms"], 5000)  # a turn is running: poll less often
        # The turn runs out: the next poll takes the lock and abandons it.
        Turn.objects.update(started_at=timezone.now() - timedelta(minutes=3))
        changed = services.get_status(self.player, match_id)
        self.assertIsNone(changed["open_turn"])
        self.assertEqual(changed["next"]["team_position"], 2)

    def test_a_poll_records_the_phone_at_most_every_15_seconds(self):
        match_id = self.new_match()
        then = timezone.now() - timedelta(seconds=5)
        Match.objects.filter(pk=match_id).update(last_seen=then)
        services.get_status(self.player, match_id)
        self.assertEqual(Match.objects.get(pk=match_id).last_seen, then)  # too recent to write again
        Match.objects.filter(pk=match_id).update(last_seen=timezone.now() - timedelta(seconds=20))
        services.get_status(self.player, match_id)
        self.assertLess(timezone.now() - Match.objects.get(pk=match_id).last_seen, timedelta(seconds=5))

    def test_overdue_turn_is_abandoned_on_the_next_status_check(self):
        match_id = self.new_match()
        started = services.start_turn(self.player, match_id)
        turn_id = started["turn"]["id"]
        Turn.objects.filter(pk=turn_id).update(started_at=timezone.now() - timedelta(minutes=3))
        status = services.get_status(self.player, match_id)
        self.assertIsNone(status["open_turn"])
        self.assertEqual(status["next"]["team_position"], 2)
        self.assertEqual(Turn.objects.get(pk=turn_id).status, "abandoned")

    def test_finished_account_matches_appear_in_history(self):
        self.player = User.objects.create_user(
            username="clark_k", email="clark@example.com", password="S3cure-pass-123"
        )
        match_id = self.new_match(rounds=(1, 2))
        for done in (10, 6, 7, 5):
            self.play(match_id, done, early=(done == 10))
        result = services.history(self.player)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["results"][0]["winner_position"], 1)

    # ----- starting again and limits -----

    def test_a_double_tap_gives_back_the_same_match(self):
        first = services.create_match(self.player)["id"]
        second = services.create_match(self.player)["id"]
        self.assertEqual(first, second)
        self.assertEqual(Match.objects.filter(guest_id=self.player.id).count(), 1)

    def test_a_new_match_abandons_one_still_waiting_for_its_cards(self):
        first = services.create_match(self.player)["id"]
        services.submit_team_names(self.player, first, ["Simba", "Chui"])
        second = services.create_match(self.player)["id"]
        self.assertNotEqual(first, second)
        self.assertEqual(Match.objects.get(pk=first).status, "abandoned")

    def test_abandoning_a_match_frees_a_place(self):
        matches = [self.new_match(names=(f"Simba{i}", "Chui")) for i in range(services.MAX_PLAYING_MATCHES)]
        services.start_turn(self.player, matches[0])  # an open turn is closed too
        payload = services.abandon(self.player, matches[0])
        self.assertEqual(payload["status"], "abandoned")
        self.assertFalse(Turn.objects.filter(match_id=matches[0], status="in_progress").exists())
        self.assertEqual(services.abandon(self.player, matches[0])["status"], "abandoned")  # repeat is fine
        self.assertEqual(services.create_match(self.player)["status"], "setting_up")

    def test_a_finished_match_cannot_be_abandoned(self):
        match_id = self.new_match(rounds=(1, 2))
        for done in (10, 6, 7, 5):
            self.play(match_id, done)
        with self.assertRaises(ApiError) as caught:
            services.abandon(self.player, match_id)
        self.assertEqual(caught.exception.error_code, "match_not_playable")

    def test_a_match_in_progress_is_kept_when_another_starts(self):
        first = self.new_match()
        services.create_match(self.player)
        self.assertEqual(Match.objects.get(pk=first).status, "in_progress")

    def test_only_a_few_matches_can_be_in_progress_at_once(self):
        for _ in range(services.MAX_PLAYING_MATCHES):
            self.new_match()
        with self.assertRaises(ApiError) as caught:
            services.create_match(self.player)
        self.assertEqual(caught.exception.error_code, "too_many_matches")

    def test_a_team_name_that_is_too_long_is_refused(self):
        match_id = services.create_match(self.player)["id"]
        with self.assertRaises(ApiError) as caught:
            services.submit_team_names(self.player, match_id, ["S" * 51, "Chui"])
        self.assertEqual(caught.exception.error_code, "team_name_too_long")

    # ----- lazy checks are kept even when the call is refused -----

    def test_an_expired_setup_stays_abandoned_after_a_refused_call(self):
        match_id = services.create_match(self.player)["id"]
        Match.objects.filter(pk=match_id).update(last_seen=timezone.now() - timedelta(minutes=2))
        with self.assertRaises(ApiError) as caught:
            services.submit_team_names(self.player, match_id, ["Simba", "Chui"])
        self.assertEqual(caught.exception.error_code, "setup_expired")
        self.assertEqual(Match.objects.get(pk=match_id).status, "abandoned")

    def test_an_overdue_turn_stays_abandoned_after_a_refused_start(self):
        match_id = self.new_match()  # no round 2 cards, so team 2's round 1 card is the last one
        started = services.start_turn(self.player, match_id)
        Turn.objects.filter(pk=started["turn"]["id"]).update(started_at=timezone.now() - timedelta(minutes=3))
        store.forget_match(match_id)  # the next card is gone, so starting is refused
        with self.assertRaises(ApiError):
            services.start_turn(self.player, match_id)
        self.assertEqual(Turn.objects.get(pk=started["turn"]["id"]).status, "abandoned")

    # ----- tiebreaker -----

    def level_after_two_rounds(self, tiebreaker_cards=(1, 2)):
        match_id = self.new_match(rounds=(1, 2))
        for position in tiebreaker_cards:
            store.put_card(match_id, 3, position, make_card(f"r3{position}"))
        for _ in range(4):
            self.play(match_id, 5)
        return match_id

    def test_the_tiebreaker_waits_until_both_cards_are_made(self):
        match_id = self.level_after_two_rounds(tiebreaker_cards=(1,))
        status = services.get_status(self.player, match_id)
        self.assertFalse(status["cards_ready"])
        with self.assertRaises(ApiError) as caught:
            services.start_turn(self.player, match_id)
        self.assertEqual(caught.exception.error_code, "cards_not_ready")

    def test_the_cards_error_reads_the_job_once(self):
        # v5 analysis, reading note 4: the error path read the round's job twice.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        match_id = self.level_after_two_rounds(tiebreaker_cards=(1,))
        with CaptureQueriesContext(connection) as queries, self.assertRaises(ApiError):
            services.start_turn(self.player, match_id)
        job_reads = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith("SELECT") and '"generations_generationjob"' in q["sql"]
        ]
        self.assertEqual(len(job_reads), 1, job_reads)

    def test_a_tiebreaker_already_played_by_team_one_is_not_turned_into_a_draw(self):
        match_id = self.level_after_two_rounds()
        self.play(match_id, 5)  # team 1 plays the tiebreaker
        store.forget_match(match_id)  # team 2's card is lost ...
        GenerationJob.objects.filter(match_id=match_id, round_number=3).update(status=JobStatus.FAILED)
        status = services.get_status(self.player, match_id)
        self.assertEqual(status["status"], "in_progress")  # ... but the match is not a draw
        services.retry(self.player, match_id)
        self.assertEqual(GenerationJob.objects.get(match_id=match_id, round_number=3).status, JobStatus.PENDING)

    # ----- history -----

    def test_history_uses_a_fixed_number_of_queries(self):
        self.player = User.objects.create_user(
            username="clark_k", email="clark@example.com", password="S3cure-pass-123"
        )
        for _ in range(3):
            match_id = self.new_match(rounds=(1, 2))
            for done in (10, 6, 7, 5):
                self.play(match_id, done, early=(done == 10))
        with self.assertNumQueries(4):  # count, matches + winners, teams, turns + teams
            result = services.history(self.player)
        self.assertEqual(result["count"], 3)

    # ----- server-side checks -----

    def test_the_early_finish_bonus_needs_the_server_clock_to_agree(self):
        match_id = self.new_match()
        started = services.start_turn(self.player, match_id)
        turn_id = started["turn"]["id"]
        Turn.objects.filter(pk=turn_id).update(started_at=timezone.now() - timedelta(seconds=100))
        payload = self.submit(match_id, turn_id, 10, early=True, attempt=2)  # a retry, 100 s in
        self.assertEqual(payload["turn"]["points"], 100)  # the words count, the bonus does not

    def test_no_bonus_once_the_server_clock_is_past_the_turn(self):
        match_id = self.new_match()
        started = services.start_turn(self.player, match_id)
        turn_id = started["turn"]["id"]
        Turn.objects.filter(pk=turn_id).update(started_at=timezone.now() - timedelta(seconds=62))
        payload = self.submit(match_id, turn_id, 10, early=True)  # in time, but not early
        self.assertEqual(payload["turn"]["points"], 100)

    def test_the_card_of_an_open_turn_can_be_fetched_again(self):
        match_id = self.new_match()
        started = services.start_turn(self.player, match_id)
        again = services.get_turn_card(self.player, match_id, started["turn"]["id"])
        self.assertEqual(again["card"], started["card"])
        self.submit(match_id, started["turn"]["id"], 5)
        with self.assertRaises(ApiError) as caught:
            services.get_turn_card(self.player, match_id, started["turn"]["id"])
        self.assertEqual(caught.exception.error_code, "turn_closed")

    def test_waiting_for_cards_ends_when_the_round_misses_its_deadline(self):
        from generations.jobs import card_deadline

        match_id = services.create_match(self.player)["id"]
        services.submit_team_names(self.player, match_id, ["Simba", "Chui"])
        GenerationJob.objects.filter(match_id=match_id).update(
            queued_at=timezone.now() - card_deadline() - timedelta(seconds=1)
        )
        self.assertEqual(services.get_status(self.player, match_id)["status"], "setup_failed")
        self.assertEqual(services.retry(self.player, match_id)["status"], "waiting_for_cards")

    def test_cards_that_arrive_after_the_deadline_need_no_retry(self):
        from generations.jobs import card_deadline

        match_id = services.create_match(self.player)["id"]
        services.submit_team_names(self.player, match_id, ["Simba", "Chui"])
        GenerationJob.objects.filter(match_id=match_id).update(
            status=JobStatus.RUNNING, queued_at=timezone.now() - card_deadline() - timedelta(seconds=1)
        )
        self.assertEqual(services.get_status(self.player, match_id)["status"], "setup_failed")
        give_cards(match_id, 1)  # the slow worker finishes after all
        self.assertEqual(services.get_status(self.player, match_id)["status"], "in_progress")

    def test_a_complete_round_is_never_failed_by_the_deadline(self):
        from generations.jobs import card_deadline

        match_id = services.create_match(self.player)["id"]
        give_cards(match_id, 1)
        GenerationJob.objects.filter(match_id=match_id).update(
            status=JobStatus.RUNNING, queued_at=timezone.now() - card_deadline() - timedelta(seconds=1)
        )
        payload = services.submit_team_names(self.player, match_id, ["Simba", "Chui"])
        self.assertEqual(payload["status"], "in_progress")

    def test_the_status_says_when_the_next_cards_failed(self):
        match_id = self.new_match()  # round 2 is never stored
        self.play(match_id, 5)
        self.play(match_id, 5)
        status = services.get_status(self.player, match_id)
        self.assertEqual((status["cards_ready"], status["cards_failed"]), (False, False))
        GenerationJob.objects.filter(match_id=match_id, round_number=2).update(status=JobStatus.FAILED)
        self.assertTrue(services.get_status(self.player, match_id)["cards_failed"])
        services.retry(self.player, match_id)
        self.assertFalse(services.get_status(self.player, match_id)["cards_failed"])
