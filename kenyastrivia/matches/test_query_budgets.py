"""Query budgets for the busiest endpoints (roadmap phase 2).

Each test sends a real request through the API client, so authentication and the
rate-limit bookkeeping count too, and fails if the endpoint sends more SQL
statements than its budget. A change that adds a statement has to raise a number
here on purpose. Run with PRINT_QUERY_COUNTS=1 to print the measured counts.
"""

import os

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from kenyastrivia.db_cache_for_tests import CacheTableInDatabase
from users.models import User

from .test_services import give_cards

FAST_HASHER = ["django.contrib.auth.hashers.MD5PasswordHasher"]
# The cache the rate-limit counters live in. Statements sent to it count against the budget.
COUNTER_CACHE = {
    "default": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "cards_cache",
        "OPTIONS": {"MAX_ENTRIES": 100_000},
    }
}

# With the rate-limit counters in the database cache, as when REDIS_URL is not set. Each DRF
# counter costs 6 statements there, and every request has two. The v4 counts, for comparison:
# poll 20 / 23 / 19, start 30, submit 24, create 25, login 27 and 18.
BUDGETS = {
    "poll_during_turn": 11,
    "poll_between_turns": 11,
    "poll_during_setup": 12,
    "start_turn": 22,
    "submit_turn": 15,
    "create_match": 19,  # was 24: its own limit is now one atomic statement, not a DRF counter
    "login_wrong_password": 16,  # 1 more in v6: the failure limit per address (issue 3)
    "login_right_password": 20,  # 2 more than v4: the atomic counters given back, the device remembered
}

# With the counters out of the database (Redis in docker-compose; the in-memory cache here
# sends no SQL either), what is left is the endpoint's own work. A quiet poll: the token's
# guest session, then the match, its teams, its turns and its stored cards, and no write.
BUDGETS_WITHOUT_COUNTERS = {
    "poll_during_turn": 5,
    "poll_between_turns": 5,
    "poll_during_setup": 6,
    "start_turn": 16,
    "submit_turn": 9,
    "create_match": 13,  # 1 more than before: the atomic match_create counter
    "login_wrong_password": 4,
    "login_right_password": 8,
}


@override_settings(CACHES=COUNTER_CACHE, PASSWORD_HASHERS=FAST_HASHER)
class QueryBudgetTests(CacheTableInDatabase, TestCase):
    budgets = BUDGETS

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def measure(self, name, send):
        with CaptureQueriesContext(connection) as queries:
            response = send()
        count = len(queries)
        if os.getenv("PRINT_QUERY_COUNTS"):
            print(f"\n{type(self).__name__} {name}: {count} statements")
            for q in queries.captured_queries:
                print("   ", q["sql"][:160])
        self.assertLessEqual(count, self.budgets[name], f"{name} sent {count} statements")
        return response

    # ----- helpers -----

    def start_guest(self):
        access = self.client.post("/api/v1/users/guest/", {}, format="json").json()["tokens"]["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    def match_in_progress(self):
        self.start_guest()
        match_id = self.client.post("/api/v1/matches/", {}, format="json").json()["id"]
        give_cards(match_id, 1)
        give_cards(match_id, 2)
        self.client.post(f"/api/v1/matches/{match_id}/teams/", {"names": ["Simba", "Chui"]}, format="json")
        return match_id

    def start(self, match_id):
        return self.client.post(f"/api/v1/matches/{match_id}/turns/start/", {}, format="json")

    def submit_body(self):
        return {"results": [{"done": True, "alias_used": False}] * 10, "attempt": 1, "early_finish": False}

    # ----- the budgets -----

    def test_poll_during_a_turn(self):
        match_id = self.match_in_progress()
        self.start(match_id)
        response = self.measure("poll_during_turn", lambda: self.client.get(f"/api/v1/matches/{match_id}/"))
        self.assertEqual(response.status_code, 200)

    def test_poll_between_turns(self):
        match_id = self.match_in_progress()
        turn = self.start(match_id).json()["turn"]
        self.client.post(f"/api/v1/matches/{match_id}/turns/{turn['id']}/submit/", self.submit_body(), format="json")
        response = self.measure("poll_between_turns", lambda: self.client.get(f"/api/v1/matches/{match_id}/"))
        self.assertEqual(response.json()["next"]["team_position"], 2)

    def test_poll_during_setup(self):
        self.start_guest()
        match_id = self.client.post("/api/v1/matches/", {}, format="json").json()["id"]
        response = self.measure("poll_during_setup", lambda: self.client.get(f"/api/v1/matches/{match_id}/"))
        self.assertEqual(response.json()["status"], "setting_up")

    def test_start_turn(self):
        match_id = self.match_in_progress()
        response = self.measure("start_turn", lambda: self.start(match_id))
        self.assertEqual(response.status_code, 201)

    def test_submit_turn(self):
        match_id = self.match_in_progress()
        turn = self.start(match_id).json()["turn"]
        path = f"/api/v1/matches/{match_id}/turns/{turn['id']}/submit/"
        response = self.measure("submit_turn", lambda: self.client.post(path, self.submit_body(), format="json"))
        self.assertEqual(response.status_code, 200)

    def test_create_match(self):
        self.start_guest()
        response = self.measure("create_match", lambda: self.client.post("/api/v1/matches/", {}, format="json"))
        self.assertEqual(response.status_code, 201)

    def test_login(self):
        User.objects.create_user(email="ann@example.com", username="ann_k", password="S3cure-pass-123")

        def login(password):
            return self.client.post(
                "/api/v1/users/login/", {"email": "ann@example.com", "password": password}, format="json"
            )

        self.assertEqual(self.measure("login_wrong_password", lambda: login("wrong")).status_code, 401)
        self.assertEqual(self.measure("login_right_password", lambda: login("S3cure-pass-123")).status_code, 200)

    def test_a_quiet_poll_writes_nothing(self):
        match_id = self.match_in_progress()
        self.start(match_id)
        self.client.get(f"/api/v1/matches/{match_id}/")  # notes that the phone is there
        with CaptureQueriesContext(connection) as queries:
            self.client.get(f"/api/v1/matches/{match_id}/")
        writes = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].split()[0] in ("INSERT", "UPDATE", "DELETE") and "cards_cache" not in q["sql"]
        ]
        self.assertEqual(writes, [])  # rate-limit counters aside
        self.assertFalse(any("FOR UPDATE" in q["sql"] for q in queries.captured_queries))

    def test_an_unchanged_poll_gets_304(self):
        match_id = self.match_in_progress()
        first = self.client.get(f"/api/v1/matches/{match_id}/")
        again = self.client.get(f"/api/v1/matches/{match_id}/", HTTP_IF_NONE_MATCH=first["ETag"])
        self.assertEqual(again.status_code, 304)
        self.start(match_id)  # something changed: the full answer again
        changed = self.client.get(f"/api/v1/matches/{match_id}/", HTTP_IF_NONE_MATCH=first["ETag"])
        self.assertEqual(changed.status_code, 200)
        self.assertIsNotNone(changed.json()["open_turn"])


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    PASSWORD_HASHERS=FAST_HASHER,
)
class QueryBudgetWithoutCounterTests(QueryBudgetTests):
    budgets = BUDGETS_WITHOUT_COUNTERS
