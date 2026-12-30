"""Races (roadmap phases 2, 4 and 8): requests that arrive at the same moment.

Every other test sends one request after another, so it cannot see two requests racing.
Here several threads wait at a barrier and then fire together, each on its own database
connection, against PostgreSQL. Each race is repeated many times, because a race that is
lost 7 times in 10 can still be won once by luck.
"""

import threading
from unittest.mock import patch

from django.core.cache import cache
from django.db import connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from generations.jobs import claim_next_job
from generations.models import GenerationJob
from users.authentication import GuestPrincipal
from users.models import FailureCounter, GuestSession, User

from . import services
from .models import Match
from .models import MatchStatus as S

LOCAL_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
FAST_HASHER = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def run_together(count, work):
    """Run work(i) in `count` threads released at the same moment; return the results in order."""
    barrier = threading.Barrier(count)
    results = [None] * count

    def runner(i):
        try:
            barrier.wait()
            results[i] = work(i)
        except Exception as exc:  # recorded, so the test reports it instead of hanging
            results[i] = exc
        finally:
            connections.close_all()  # each thread's own connection, or the test database stays busy

    threads = [threading.Thread(target=runner, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


@override_settings(CACHES=LOCAL_CACHE, PASSWORD_HASHERS=FAST_HASHER)
class CreateMatchRaceTests(TransactionTestCase):
    RUNS = 50

    def setUp(self):
        self.player = GuestPrincipal(GuestSession.objects.create())

    def race_creates(self):
        for run in range(self.RUNS):
            payloads = run_together(2, lambda i: services.create_match(self.player))
            for p in payloads:
                self.assertIsInstance(p, dict, f"run {run}: {p!r}")
            self.assertEqual(payloads[0]["id"], payloads[1]["id"], f"run {run}: two matches")
            self.assertEqual(Match.objects.filter(guest_id=self.player.id, status=S.SETTING_UP).count(), 1)
            Match.objects.filter(guest_id=self.player.id).update(status=S.ABANDONED)  # the next run starts clean

    def test_two_creates_at_the_same_moment_give_one_match(self):
        # Issue 7: v4 made two matches in 7 of 10 tries.
        self.race_creates()

    def test_the_database_still_holds_the_rule_without_the_lock(self):
        # Take away the lock on the player's row: the one_setup_match_per_guest constraint
        # refuses the second match, and the loser is handed the winner's match.
        with patch.object(services, "_lock_owner", lambda user: None):
            self.race_creates()


@override_settings(CACHES=LOCAL_CACHE, PASSWORD_HASHERS=FAST_HASHER)
class LoginBurstTests(TransactionTestCase):
    RUNS = 20
    BURST = 20

    def setUp(self):
        User.objects.create_user(email="ann@example.com", username="ann_k", password="S3cure-pass-123")

    def test_a_burst_of_wrong_passwords_gets_exactly_the_limit_checked(self):
        # Issue 5: v4 checked 15 of 20 simultaneous wrong passwords against a limit of 5.
        checks = []
        real_check = User.check_password

        def slow_check(user, raw):
            checks.append(1)
            threading.Event().wait(0.05)  # as slow as real hashing makes the gap between check and count
            return real_check(user, raw)

        def login(i):
            client = APIClient()
            return client.post(
                "/api/v1/users/login/",
                {"email": "ann@example.com", "password": "wrong"},
                format="json",
                REMOTE_ADDR="10.0.0.1",
            ).status_code

        # The burst must not straddle the end of a minute: fixed windows let a limit double
        # across that edge (a documented trade-off, see users/login_guard.py). This test is
        # about requests that arrive together, so the guard's clock stays in one window.
        with (
            patch.object(User, "check_password", slow_check),
            patch("users.login_guard.time.time", return_value=1_800_000_000.0),
        ):
            for run in range(self.RUNS):
                checks.clear()
                cache.clear()
                FailureCounter.objects.all().delete()
                codes = run_together(self.BURST, login)
                self.assertEqual(len(checks), 5, f"run {run}: {len(checks)} passwords checked, {codes}")
                self.assertEqual((codes.count(401), codes.count(429)), (5, 15), f"run {run}: {codes}")
                # and every failure was recorded: none overwrote another
                recorded = FailureCounter.objects.filter(key__contains=":pair:").values_list("count", flat=True)
                self.assertEqual(sum(recorded), 5)


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class OpenEndpointBurstTests(TransactionTestCase):
    """v5 analysis, issue 3: DRF's limits read, check and write back, so 40 guests sent at
    once all got through a limit of 20. The atomic limit must let through exactly the limit,
    on the database cache (the laptop) and on a cache that is not the database (Redis in
    compose; the local-memory cache stands in for it here)."""

    RUNS = 5  # each burst opens 40 connections (about 3 s on Windows); the counter has no luck to repeat
    WINDOW_START = 1_800_000_000.0  # the start of an hour: the burst cannot straddle a window

    def burst(self, count, path, body):
        def send(i):
            data = body(i) if body else {}
            return APIClient().post(f"/api/v1/users/{path}", data, format="json", REMOTE_ADDR="10.0.0.7").status_code

        with patch("users.throttles.time.time", return_value=self.WINDOW_START):
            return run_together(count, send)

    def check_guests(self):
        for run in range(self.RUNS):
            FailureCounter.objects.all().delete()
            GuestSession.objects.all().delete()
            cache.clear()
            codes = self.burst(40, "guest/", None)
            self.assertEqual((codes.count(201), codes.count(429)), (20, 20), f"run {run}: {codes}")
            self.assertEqual(GuestSession.objects.count(), 20, f"run {run}")

    def test_forty_guests_at_once_make_exactly_twenty_with_the_database_cache(self):
        self.check_guests()

    @override_settings(CACHES=LOCAL_CACHE)
    def test_forty_guests_at_once_make_exactly_twenty_with_another_cache(self):
        self.check_guests()

    def test_thirty_sign_ups_at_once_make_exactly_ten(self):
        for run in range(self.RUNS):
            FailureCounter.objects.all().delete()
            User.objects.all().delete()
            cache.clear()
            codes = self.burst(
                30,
                "signup/",
                lambda i: {
                    "email": f"p{i}@example.com",
                    "username": f"player_{i}",
                    "password": "S3cure-pass-123",
                },
            )
            self.assertEqual((codes.count(201), codes.count(429)), (10, 20), f"run {run}: {codes}")
            self.assertEqual(User.objects.count(), 10, f"run {run}")


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class ClassroomSignInTests(TransactionTestCase):
    """v6 analysis, issue 3, written as the story it is about, through the whole stack (every DRF
    throttle, the sign-in guard, the database cache): 30 students on one Wi-Fi sign in at the
    same moment; one keeps mistyping; the owner still gets in. With DRF's login limit counted
    per address, 10 of the 30 got in and one student's typos locked out the room."""

    RUNS = 5
    ROOM = "10.0.0.7"  # every phone in the room reaches the server from this address
    PASSWORD = "S3cure-pass-123"

    def sign_in(self, email, password, device=None):
        body = {"email": email, "password": password}
        if device:
            body["device_token"] = device
        return APIClient().post("/api/v1/users/login/", body, format="json", REMOTE_ADDR=self.ROOM)

    def test_a_classroom_signs_in_together_and_the_owner_is_never_locked_out(self):
        students = [f"s{i}@example.com" for i in range(30)]
        with patch("users.throttles.time.time", return_value=OpenEndpointBurstTests.WINDOW_START):
            for run in range(self.RUNS):
                FailureCounter.objects.all().delete()
                User.objects.all().delete()
                cache.clear()
                for i, email in enumerate(["owner@example.com", *students]):
                    User.objects.create_user(username=f"player_{i}", email=email, password=self.PASSWORD)
                device = self.sign_in("owner@example.com", self.PASSWORD).json()["device_token"]

                codes = run_together(30, lambda i: self.sign_in(students[i], self.PASSWORD).status_code)
                self.assertEqual(codes, [200] * 30, f"run {run}")

                typos = [self.sign_in(students[0], "wrong").status_code for _ in range(10)]
                self.assertEqual(typos, [401] * 5 + [429] * 5, f"run {run}")  # the guard slows them

                self.assertEqual(self.sign_in("owner@example.com", self.PASSWORD, device).status_code, 200)
                self.assertEqual(self.sign_in("owner@example.com", self.PASSWORD).status_code, 200)  # a new phone
                self.assertEqual(self.sign_in(students[1], self.PASSWORD).status_code, 200)  # a classmate


@override_settings(CACHES=LOCAL_CACHE)
class TwoWorkerTests(TransactionTestCase):
    def test_two_workers_never_take_the_same_job(self):
        import uuid

        GenerationJob.objects.bulk_create([GenerationJob(match_id=uuid.uuid4(), round_number=1) for _ in range(40)])

        def drain(i):
            taken = []
            while (job := claim_next_job()) is not None:
                taken.append(job.pk)
            return taken

        first, second = run_together(2, drain)
        self.assertEqual(len(first) + len(second), 40)
        self.assertFalse(set(first) & set(second))
