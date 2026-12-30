from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.hashers import check_password
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle

from kenyastrivia.middleware import ADMIN_DEVICE_COOKIE

from .models import FailureCounter, GuestSession, User

PASSWORD = "S3cure-pass-123"
LOCAL_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
FAST_HASHER = ["django.contrib.auth.hashers.MD5PasswordHasher"]  # tests only: real hashing is slow on purpose
# The sign-in guard counts in fixed minute and hour windows. Its tests start at the very
# beginning of an hour, so no window can end halfway through a test.
WINDOW_START = 1_800_000_000.0  # a multiple of 3600


class FixedClock:
    """Freeze the login guard's clock at WINDOW_START; advance it with self.clock.return_value."""

    def setUp(self):
        super().setUp()
        patcher = patch("users.login_guard.time.time", return_value=WINDOW_START)
        self.clock = patcher.start()
        self.addCleanup(patcher.stop)


@override_settings(CACHES=LOCAL_CACHE, PASSWORD_HASHERS=FAST_HASHER)
class ApiTestCase(TestCase):
    def setUp(self):
        cache.clear()  # throttle counters live in the cache
        self.client = APIClient()

    def post(self, path, data=None, **kwargs):
        return self.client.post(f"/api/v1/users/{path}", data or {}, format="json", **kwargs)

    def sign_up(self, email="ann@example.com", username="ann_k", password=PASSWORD):
        return self.post("signup/", {"email": email, "username": username, "password": password})

    def use(self, access):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")


class SignUpTests(ApiTestCase):
    def test_sign_up_returns_the_profile_and_tokens(self):
        response = self.sign_up(email="  Ann@Example.COM ")
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["user"]["email"], "ann@example.com")
        self.assertEqual(set(body["tokens"]), {"access", "refresh"})

    def test_an_email_in_another_case_is_already_registered(self):
        self.sign_up()
        response = self.sign_up(email="ANN@example.com", username="other")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "email_already_registered"))

    def test_a_username_in_another_case_is_taken(self):
        self.sign_up()
        response = self.sign_up(email="bob@example.com", username="ANN_K")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "username_taken"))

    def test_a_weak_password_is_refused(self):
        response = self.sign_up(password="123")
        self.assertEqual((response.status_code, response.json()["code"]), (400, "weak_password"))

    def test_a_bad_email_or_username_is_refused(self):
        self.assertEqual(self.sign_up(email="nope").json()["code"], "invalid_email")
        self.assertEqual(self.sign_up(username="a b").json()["code"], "invalid_username")
        self.assertEqual(self.sign_up(username="").json()["code"], "username_missing")

    def test_username_available(self):
        self.sign_up()
        taken = self.client.get("/api/v1/users/username-available/", {"username": "Ann_K"})
        free = self.client.get("/api/v1/users/username-available/", {"username": "zawadi"})
        self.assertEqual((taken.json(), free.json()), ({"available": False}, {"available": True}))

    def test_the_manager_stores_emails_in_lower_case(self):
        user = User.objects.create_user(email=" Zed@Example.com", username="zed", password=PASSWORD)
        self.assertEqual(user.email, "zed@example.com")


class LoginTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.sign_up()

    def test_login_with_any_case_of_the_email(self):
        response = self.post("login/", {"email": "ANN@example.com", "password": PASSWORD})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["username"], "ann_k")

    def test_a_wrong_password_and_an_unknown_email_get_the_same_answer(self):
        wrong = self.post("login/", {"email": "ann@example.com", "password": "wrong-password"})
        unknown = self.post("login/", {"email": "nobody@example.com", "password": PASSWORD})
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(wrong.json(), unknown.json())

    def test_an_inactive_account_cannot_log_in(self):
        User.objects.update(is_active=False)
        response = self.post("login/", {"email": "ann@example.com", "password": PASSWORD})
        self.assertEqual(response.json()["code"], "invalid_credentials")

    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"login": "2/min"})
    def test_repeated_logins_are_rate_limited(self):
        for _ in range(2):
            self.post("login/", {"email": "ann@example.com", "password": "wrong-password"})
        response = self.post("login/", {"email": "ann@example.com", "password": PASSWORD})
        self.assertEqual((response.status_code, response.json()["code"]), (429, "rate_limited"))
        self.assertIn("Retry-After", response)


class TokenTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.tokens = self.sign_up().json()["tokens"]

    def test_profile_needs_a_token(self):
        response = self.client.get("/api/v1/users/me/")
        self.assertEqual((response.status_code, response.json()["code"]), (401, "not_authenticated"))

    def test_profile_with_an_account_token(self):
        self.use(self.tokens["access"])
        self.assertEqual(self.client.get("/api/v1/users/me/").json()["email"], "ann@example.com")

    def test_refresh_rotates_and_the_old_refresh_token_stops_working(self):
        first = self.post("refresh/", {"refresh": self.tokens["refresh"]})
        self.assertEqual(first.status_code, 200)
        self.assertIn("refresh", first.json())
        again = self.post("refresh/", {"refresh": self.tokens["refresh"]})
        self.assertEqual((again.status_code, again.json()["code"]), (401, "refresh_token_invalid"))

    def test_logout_blacklists_the_refresh_token(self):
        self.assertEqual(self.post("logout/", {"refresh": self.tokens["refresh"]}).status_code, 204)
        response = self.post("refresh/", {"refresh": self.tokens["refresh"]})
        self.assertEqual(response.json()["code"], "refresh_token_invalid")

    def test_logout_with_a_bad_token_still_succeeds(self):
        self.assertEqual(self.post("logout/", {"refresh": "garbage"}).status_code, 204)

    def test_a_bad_access_token_does_not_block_open_endpoints(self):
        self.use("garbage")
        self.assertEqual(self.post("login/", {"email": "ann@example.com", "password": PASSWORD}).status_code, 200)


class GuestTests(ApiTestCase):
    def start_guest(self):
        response = self.post("guest/")
        self.assertEqual(response.status_code, 201)
        return response.json()

    def test_a_guest_can_play(self):
        self.use(self.start_guest()["tokens"]["access"])
        response = self.client.post("/api/v1/matches/", {}, format="json")
        self.assertEqual(response.status_code, 201)

    def test_a_guest_cannot_see_the_profile_or_history(self):
        self.use(self.start_guest()["tokens"]["access"])
        for path in ("/api/v1/users/me/", "/api/v1/matches/history/"):
            response = self.client.get(path)
            self.assertEqual((response.status_code, response.json()["code"]), (403, "guest_not_allowed"))

    def test_an_expired_guest_session_is_refused(self):
        guest = self.start_guest()
        GuestSession.objects.filter(pk=guest["guest"]["id"]).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.use(guest["tokens"]["access"])
        response = self.client.post("/api/v1/matches/", {}, format="json")
        self.assertEqual(response.status_code, 401)

    def test_a_deleted_guest_session_is_refused(self):
        guest = self.start_guest()
        GuestSession.objects.all().delete()
        self.use(guest["tokens"]["access"])
        self.assertEqual(self.client.post("/api/v1/matches/", {}, format="json").status_code, 401)


class ErrorShapeTests(ApiTestCase):
    """Every error has the same shape, including the ones DRF raises itself."""

    def setUp(self):
        super().setUp()
        self.use(self.sign_up().json()["tokens"]["access"])

    def assertError(self, response, status, code):
        self.assertEqual(response.status_code, status)
        self.assertEqual(set(response.json()), {"code", "message"})
        self.assertEqual(response.json()["code"], code)

    def test_bad_json(self):
        match_id = self.client.post("/api/v1/matches/", {}, format="json").json()["id"]
        response = self.client.post(f"/api/v1/matches/{match_id}/teams/", "{not json", content_type="application/json")
        self.assertError(response, 400, "parse_error")

    def test_wrong_method(self):
        self.assertError(self.client.delete("/api/v1/users/me/"), 405, "method_not_allowed")

    def test_unknown_match(self):
        self.assertError(self.client.get("/api/v1/matches/not-a-uuid/"), 404, "match_not_found")


@override_settings(CACHES=LOCAL_CACHE, PASSWORD_HASHERS=FAST_HASHER)
class AdminTests(TestCase):
    def test_an_account_can_be_added_in_the_admin(self):
        admin = User.objects.create_superuser(email="boss@example.com", username="boss", password=PASSWORD)
        self.client.force_login(admin)
        self.assertEqual(self.client.get(reverse("admin:users_user_changelist")).status_code, 200)
        response = self.client.post(
            reverse("admin:users_user_add"),
            {
                "email": "New@Example.com",
                "username": "newbie",
                "password1": PASSWORD,
                "password2": PASSWORD,
            },
        )
        errors = getattr(response, "context", None) and response.context["adminform"].form.errors
        self.assertEqual(response.status_code, 302, errors)
        user = User.objects.get(username="newbie")
        self.assertEqual(user.email, "new@example.com")
        self.assertTrue(check_password(PASSWORD, user.password))
        self.assertEqual(self.client.get(reverse("admin:users_user_change", args=[user.pk])).status_code, 200)


@override_settings(CACHES=LOCAL_CACHE, PASSWORD_HASHERS=FAST_HASHER)
class AdminLoginLimitTests(FixedClock, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        User.objects.create_superuser(email="boss@example.com", username="boss", password=PASSWORD)

    def admin_login(self, password, address, email="boss@example.com"):
        return self.client.post(
            reverse("admin:login"),
            {"username": email, "password": password, "next": reverse("admin:index")},
            REMOTE_ADDR=address,
        )

    def test_the_admin_login_refuses_after_a_few_wrong_passwords(self):
        for _ in range(5):
            self.assertEqual(self.admin_login("wrong", "10.0.0.1").status_code, 200)  # the form again
        self.assertEqual(self.admin_login(PASSWORD, "10.0.0.1").status_code, 429)
        self.assertEqual(self.admin_login(PASSWORD, "10.0.0.2").status_code, 302)  # signed in

    def test_one_address_cannot_try_every_staff_email(self):
        for i in range(12):
            User.objects.create_user(
                email=f"staff{i}@example.com", username=f"staff{i}", password=PASSWORD, is_staff=True
            )
        codes = [self.admin_login("wrong", "10.0.0.1", email=f"staff{i}@example.com").status_code for i in range(12)]
        self.assertEqual(codes, [200] * 10 + [429] * 2)  # ADMIN_LOGIN_ADDRESS_FAILURE_RATE, 10 an hour
        self.assertEqual(self.admin_login(PASSWORD, "10.0.0.2").status_code, 302)  # other addresses are fine

    @override_settings(LOGIN_ACCOUNT_FAILURE_RATE="3/hour")
    def test_the_owners_browser_keeps_a_device_cookie(self):
        self.assertEqual(self.admin_login(PASSWORD, "10.0.0.9").status_code, 302)
        cookie = self.client.cookies[ADMIN_DEVICE_COOKIE]
        self.assertEqual(cookie["path"], reverse("admin:index"))
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.client.logout()  # the test client's logout drops every cookie; a browser keeps this one
        self.client.cookies[ADMIN_DEVICE_COOKIE] = cookie.value

        def stranger(password, address):
            return Client().post(
                reverse("admin:login"), {"username": "boss@example.com", "password": password}, REMOTE_ADDR=address
            )

        for i in range(3):
            stranger("wrong", f"10.0.1.{i}")  # the account reaches its cap
        stranger("wrong", "10.0.0.9")  # the slow lane's slot, from the owner's own address
        self.assertEqual(stranger(PASSWORD, "10.0.0.9").status_code, 429)
        self.assertEqual(self.admin_login(PASSWORD, "10.0.0.9").status_code, 302)  # the owner's browser

    def test_the_outcome_comes_from_django_not_from_the_page(self):
        # A right password for an account without staff rights re-shows the form (200), as a
        # wrong one does. It is not a failed password, so it must not count as one.
        User.objects.create_user(email="ann@example.com", username="ann_k", password=PASSWORD)
        for _ in range(8):
            self.assertEqual(self.admin_login(PASSWORD, "10.0.0.1", email="ann@example.com").status_code, 200)
        self.assertFalse(FailureCounter.objects.filter(count__gt=0).exists())


class MalformedRequestTests(ApiTestCase):
    """Requests the earlier code answered with a 500 (as found in the external review)."""

    def assertRefused(self, response, status=400):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(set(response.json()), {"code", "message"})

    def test_a_json_list_instead_of_an_object(self):
        for path in ("signup/", "login/", "refresh/", "logout/"):
            with self.subTest(path=path):
                self.assertRefused(self.post(path, [1, 2]))

    def test_numbers_instead_of_text(self):
        self.assertRefused(self.post("signup/", {"email": 5, "username": "ann_k", "password": PASSWORD}))
        self.assertRefused(self.post("signup/", {"email": "a@b.co", "username": 7, "password": PASSWORD}))
        self.assertRefused(self.post("signup/", {"email": "a@b.co", "username": "ann_k", "password": 123456789}))
        self.assertRefused(self.post("login/", {"email": 5, "password": PASSWORD}))
        self.assertRefused(self.post("login/", {"email": "a@b.co", "password": ["x"]}))
        self.assertRefused(self.post("refresh/", {"refresh": 5}))

    def test_refreshing_the_token_of_a_deleted_account(self):
        tokens = self.sign_up().json()["tokens"]
        User.objects.all().delete()
        response = self.post("refresh/", {"refresh": tokens["refresh"]})
        self.assertEqual((response.status_code, response.json()["code"]), (401, "refresh_token_invalid"))

    def test_refreshing_the_token_of_a_deactivated_account(self):
        tokens = self.sign_up().json()["tokens"]
        User.objects.update(is_active=False)
        response = self.post("refresh/", {"refresh": tokens["refresh"]})
        self.assertEqual((response.status_code, response.json()["code"]), (401, "refresh_token_invalid"))

    def test_a_body_that_is_too_large(self):
        response = self.post("login/", {"email": "a@b.co", "password": "x" * 70_000})
        self.assertEqual((response.status_code, response.json()["code"]), (413, "request_too_large"))


class RateLimitTests(FixedClock, ApiTestCase):
    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"username_check": "2/min"})
    def test_x_forwarded_for_does_not_dodge_a_limit(self):
        for i in range(2):
            self.client.get(
                "/api/v1/users/username-available/", {"username": "zawadi"}, HTTP_X_FORWARDED_FOR=f"10.0.0.{i}"
            )
        response = self.client.get(
            "/api/v1/users/username-available/", {"username": "zawadi"}, HTTP_X_FORWARDED_FOR="10.9.9.9"
        )
        self.assertEqual(response.status_code, 429)

    def login(self, password, address, email="ann@example.com", device=None):
        body = {"email": email, "password": password}
        if device:
            body["device_token"] = device
        return self.post("login/", body, REMOTE_ADDR=address)

    def test_wrong_passwords_from_one_address_do_not_lock_out_the_owner(self):
        self.sign_up()
        for _ in range(5):
            self.assertEqual(self.login("wrong", "10.0.0.1").status_code, 401)
        refused = self.login(PASSWORD, "10.0.0.1")  # that address must wait, even with the right password
        self.assertEqual((refused.status_code, refused.json()["code"]), (429, "rate_limited"))
        self.assertIn("Retry-After", refused)
        self.assertEqual(self.login(PASSWORD, "10.0.0.2").status_code, 200)  # the owner elsewhere

    # 20 sign-ins in a minute: the login limit is raised, because the guard is what is tested.
    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"login": "100/min", "signup": "10/hour"})
    def test_only_failures_count_and_a_success_clears_the_devices_own(self):
        self.sign_up()
        for _ in range(4):
            self.login("wrong", "10.0.0.1")
        device = self.login(PASSWORD, "10.0.0.1").json()["device_token"]
        for _ in range(3):
            for _ in range(4):
                self.assertEqual(self.login("wrong", "10.0.0.1", device=device).status_code, 401)
            self.assertEqual(self.login(PASSWORD, "10.0.0.1", device=device).status_code, 200)

    def test_a_new_phone_signing_in_does_not_give_a_guesser_in_the_room_fresh_guesses(self):
        # v6 analysis, errors found while reading, item 4.
        self.sign_up()
        for _ in range(4):
            self.assertEqual(self.login("wrong", "10.0.0.1").status_code, 401)  # the guesser
        self.assertEqual(self.login(PASSWORD, "10.0.0.1").status_code, 200)  # the owner, new phone
        self.assertEqual(self.login("wrong", "10.0.0.1").status_code, 401)  # the guesser's 5th
        self.assertEqual(self.login("wrong", "10.0.0.1").status_code, 429)  # not a fresh 5

    @override_settings(LOGIN_ACCOUNT_FAILURE_RATE="3/hour")
    def test_past_the_account_cap_new_addresses_share_one_slow_lane(self):
        self.sign_up()
        for i in range(3):
            self.assertEqual(self.login("wrong", f"10.0.1.{i}").status_code, 401)
        # The account is past its cap: 20 fresh addresses in one minute get one password check
        # between them (v4 gave each new address a guess).
        codes = [self.login("wrong", f"10.0.2.{i}").status_code for i in range(20)]
        self.assertEqual((codes.count(401), codes.count(429)), (1, 19))
        # The owner on an address it never signed in from waits at most a minute, never longer.
        self.assertEqual(self.login(PASSWORD, "10.0.3.1").status_code, 429)
        self.clock.return_value += 60
        self.assertEqual(self.login(PASSWORD, "10.0.3.1").status_code, 200)

    @override_settings(LOGIN_ACCOUNT_FAILURE_RATE="3/hour")
    def test_past_the_account_cap_the_owners_own_device_is_not_slowed(self):
        self.sign_up()
        phone = self.login(PASSWORD, "10.0.9.9").json()["device_token"]  # the owner's phone, earlier
        for i in range(3):
            self.assertEqual(self.login("wrong", f"10.0.1.{i}").status_code, 401)  # the cap is reached
        self.assertEqual(self.login("wrong", "10.0.2.1").status_code, 401)  # takes the slow lane's slot
        self.assertEqual(self.login(PASSWORD, "10.0.2.2").status_code, 429)  # a stranger must wait
        # The owner's phone carries on, from wherever it is now.
        self.assertEqual(self.login(PASSWORD, "10.0.7.7", device=phone).status_code, 200)

    @override_settings(LOGIN_ACCOUNT_FAILURE_RATE="3/hour")
    def test_a_shared_classroom_address_is_not_trusted(self):
        # v5 analysis, issue 6: trust was per address, so once the owner signed in on the
        # room's Wi-Fi, everyone else in the room skipped the slow lane.
        self.sign_up()
        room = "10.0.5.5"
        phone = self.login(PASSWORD, room).json()["device_token"]  # the owner, on the room's Wi-Fi
        for i in range(3):
            self.login("wrong", f"10.0.1.{i}")  # the account reaches its cap
        # A classmate on the same address, without the owner's phone, gets the slow lane:
        # one attempt, then a wait.
        self.assertEqual(self.login("wrong", room).status_code, 401)
        self.assertEqual(self.login("wrong", room).status_code, 429)
        # The owner's phone on that same address is not slowed.
        self.assertEqual(self.login(PASSWORD, room, device=phone).status_code, 200)

    @override_settings(LOGIN_ACCOUNT_FAILURE_RATE="3/hour")
    def test_a_made_up_device_token_earns_nothing(self):
        self.sign_up()
        for i in range(3):
            self.login("wrong", f"10.0.1.{i}")
        made_up = "A" * 43
        self.assertEqual(self.login("wrong", "10.0.2.1", device=made_up).status_code, 401)  # the slow lane's slot
        self.assertEqual(self.login(PASSWORD, "10.0.2.2", device=made_up).status_code, 429)
        self.assertEqual(self.login(PASSWORD, "10.0.2.3", device="not a token").status_code, 429)

    def test_classmates_failures_do_not_use_up_the_owners_attempts(self):
        self.sign_up()
        room = "10.0.5.5"
        phone = self.login(PASSWORD, room).json()["device_token"]
        for _ in range(5):
            self.assertEqual(self.login("wrong", room).status_code, 401)  # someone else in the room
        self.assertEqual(self.login(PASSWORD, room).status_code, 429)  # the room's address must wait
        self.assertEqual(self.login(PASSWORD, room, device=phone).status_code, 200)  # the owner need not

    def test_the_device_token_is_handed_out_kept_and_never_stored(self):
        first = self.sign_up().json()["device_token"]
        self.assertGreaterEqual(len(first), 43)
        self.assertEqual(self.login(PASSWORD, "10.0.0.1", device=first).json()["device_token"], first)
        fresh = self.login(PASSWORD, "10.0.0.1").json()["device_token"]  # a phone without one gets one
        self.assertNotEqual(fresh, first)
        keys = " ".join(FailureCounter.objects.values_list("key", flat=True))
        self.assertNotIn(first, keys)
        self.assertNotIn(fresh, keys)

    def test_an_ipv6_network_counts_as_one_address(self):
        self.sign_up()
        for i in range(5):
            self.assertEqual(self.login("wrong", f"2001:db8:1:2::{i + 1}").status_code, 401)
        # Another address in the same /64 is the same machine as far as the limits go ...
        self.assertEqual(self.login(PASSWORD, "2001:db8:1:2::99").status_code, 429)
        # ... while another /64 is not.
        self.assertEqual(self.login(PASSWORD, "2001:db8:1:3::1").status_code, 200)

    def test_failures_for_one_email_do_not_affect_another(self):
        self.sign_up()
        self.sign_up(email="bob@example.com", username="bob_k")
        for _ in range(5):
            self.login("wrong", "10.0.0.1")
        self.assertEqual(self.login(PASSWORD, "10.0.0.1", email="bob@example.com").status_code, 200)

    def test_the_login_limit_is_per_address_and_email(self):
        # v6 analysis, issue 3: per address only, one classroom shared 10 attempts a minute.
        for i in range(10):
            self.assertEqual(self.login("wrong", "10.0.0.1", email=f"nobody{i}@example.com").status_code, 401)
        self.sign_up()
        self.assertEqual(self.login(PASSWORD, "10.0.0.1").status_code, 200)

    @override_settings(LOGIN_ADDRESS_FAILURE_RATE="3/hour")
    def test_one_address_trying_account_after_account_is_stopped_but_not_the_owner(self):
        self.sign_up()
        phone = self.login(PASSWORD, "10.0.9.9").json()["device_token"]
        for i in range(3):
            self.assertEqual(self.login("wrong", "10.0.0.1", email=f"nobody{i}@example.com").status_code, 401)
        refused = self.login("wrong", "10.0.0.1", email="nobody9@example.com")
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(self.login(PASSWORD, "10.0.0.1").status_code, 429)  # a new phone in that room waits
        self.assertEqual(self.login(PASSWORD, "10.0.0.1", device=phone).status_code, 200)  # the owner's does not
        # Right passwords cost the address nothing.
        for _ in range(5):
            self.assertEqual(self.login(PASSWORD, "10.0.0.2", device=phone).status_code, 200)

    def test_a_login_body_that_is_not_json_is_a_400(self):
        response = self.client.post(
            "/api/v1/users/login/", data="{not json", content_type="application/json", REMOTE_ADDR="10.0.0.1"
        )
        self.assertEqual(response.status_code, 400)

    @override_settings(LOGIN_ACCOUNT_FAILURE_RATE="3/hour")
    def test_a_password_change_revokes_every_trusted_device(self):
        # v6 analysis, issue 10: trust used to outlive the password it was earned with.
        self.sign_up()
        phone = self.login(PASSWORD, "10.0.9.9").json()["device_token"]
        user = User.objects.get(email="ann@example.com")
        user.set_password("N3w-pass-456")
        user.save()
        for i in range(3):
            self.login("wrong", f"10.0.1.{i}")  # the account reaches its cap
        self.assertEqual(self.login("wrong", "10.0.2.1", device=phone).status_code, 401)  # the slow lane's slot
        self.assertEqual(self.login("N3w-pass-456", "10.0.2.1", device=phone).status_code, 429)  # not trusted now
        self.clock.return_value += 60
        renewed = self.login("N3w-pass-456", "10.0.2.1", device=phone).json()["device_token"]
        self.assertNotEqual(renewed, phone)  # a new token, trusted again

    def test_only_a_password_change_revokes_and_only_for_that_account(self):
        self.sign_up()
        self.sign_up(email="bob@example.com", username="bob_k")
        self.login(PASSWORD, "10.0.0.1")
        self.login(PASSWORD, "10.0.0.1", email="bob@example.com")
        trusted = lambda: FailureCounter.objects.filter(key__contains=":trust:").count()  # noqa: E731
        self.assertEqual(trusted(), 4)  # sign-up and login, for each
        ann = User.objects.get(email="ann@example.com")
        ann.username = "ann_new"
        ann.save()  # no password change
        self.assertEqual(trusted(), 4)
        ann.set_password("N3w-pass-456")
        ann.save()
        self.assertEqual(trusted(), 2)  # Bob's are untouched

    def test_a_password_changed_in_the_admin_revokes_trust(self):
        self.sign_up()
        self.login(PASSWORD, "10.0.0.1")
        user = User.objects.get(email="ann@example.com")
        boss = User.objects.create_superuser(email="boss@example.com", username="boss", password=PASSWORD)
        admin = Client()
        admin.force_login(boss)
        # Django's UserAdmin names this URL auth_user_password_change for any user model.
        response = admin.post(
            reverse("admin:auth_user_password_change", args=[user.pk]),
            {"password1": "N3w-pass-456", "password2": "N3w-pass-456", "usable_password": "true"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(FailureCounter.objects.filter(key__contains=":trust:").exists())

    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"guest": "2/hour"})
    def test_guest_sessions_are_limited_per_address(self):
        for _ in range(2):
            self.assertEqual(self.post("guest/").status_code, 201)
        self.assertEqual(self.post("guest/").status_code, 429)


class AtomicLimitTests(ApiTestCase):
    """The limits on guest, signup, match_create and match_retry (users.throttles.AtomicScopedThrottle).
    The burst itself, on real threads, is in matches/test_concurrency.py."""

    def setUp(self):
        super().setUp()
        patcher = patch("users.throttles.time.time", return_value=WINDOW_START)
        self.clock = patcher.start()
        self.addCleanup(patcher.stop)

    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"guest": "3/hour"})
    def test_the_limit_holds_and_says_when_to_come_back(self):
        codes = [self.post("guest/").status_code for _ in range(5)]
        self.assertEqual(codes, [201, 201, 201, 429, 429])
        refused = self.post("guest/")
        self.assertEqual(refused.json()["code"], "rate_limited")
        self.assertEqual(refused["Retry-After"], "3600")  # the window started this second
        self.assertEqual(GuestSession.objects.count(), 3)

    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"guest": "3/hour"})
    def test_a_refused_request_gives_its_count_back(self):
        for _ in range(6):
            self.post("guest/")
        counts = list(FailureCounter.objects.filter(key__startswith="rate:").values_list("count", flat=True))
        self.assertEqual(counts, [3])  # only the three that got through

    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"guest": "3/hour"})
    def test_the_limit_slides_instead_of_resetting_at_the_hour(self):
        for _ in range(3):
            self.post("guest/")
        # Half way into the next hour, half of the last hour's 3 still counts: 1.5 of 3 used.
        self.clock.return_value = WINDOW_START + 3600 + 1800
        self.assertEqual(self.post("guest/").status_code, 201)
        refused = self.post("guest/")
        self.assertEqual(refused.status_code, 429)
        # 2 this hour + 3 x (what is left of the last hour) <= 3 once 2/3 of this hour has passed
        self.assertEqual(refused["Retry-After"], "600")
        self.clock.return_value = WINDOW_START + 3600 + 2400
        self.assertEqual(self.post("guest/").status_code, 201)

    def test_the_limit_is_per_address_and_stores_no_address(self):
        with patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"guest": "1/hour"}):
            self.assertEqual(self.post("guest/", REMOTE_ADDR="10.0.0.1").status_code, 201)
            self.assertEqual(self.post("guest/", REMOTE_ADDR="10.0.0.1").status_code, 429)
            self.assertEqual(self.post("guest/", REMOTE_ADDR="10.0.0.2").status_code, 201)
        keys = FailureCounter.objects.values_list("key", flat=True)
        self.assertFalse([k for k in keys if "10.0.0" in k])

    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"signup": "2/hour"})
    def test_sign_up_uses_it(self):
        self.assertEqual(self.sign_up().status_code, 201)
        self.assertEqual(self.sign_up(email="bob@example.com", username="bob_k").status_code, 201)
        self.assertEqual(self.sign_up(email="cy@example.com", username="cy_k").status_code, 429)

    @patch.object(SimpleRateThrottle, "THROTTLE_RATES", {"anon": "5/min", "guest": "20/hour"})
    def test_a_request_the_floor_refused_takes_no_place(self):
        # v6 analysis, issue 9: DRF asks every throttle, so the guest limit used to count these too.
        codes = [self.post("guest/").status_code for _ in range(10)]
        self.assertEqual(codes, [201] * 5 + [429] * 5)
        self.assertEqual(GuestSession.objects.count(), 5)
        counts = list(FailureCounter.objects.filter(key__startswith="rate:").values_list("count", flat=True))
        self.assertEqual(counts, [5])
        self.assertEqual(self.post("guest/")["Retry-After"], "60")  # the floor's wait

    @patch.object(ScopedRateThrottle, "THROTTLE_RATES", {"match_create": "2/hour", "guest": "20/hour"})
    def test_creating_matches_uses_it_per_player(self):
        self.use(self.post("guest/").json()["tokens"]["access"])
        codes = [self.client.post("/api/v1/matches/", {}, format="json").status_code for _ in range(3)]
        self.assertEqual(codes, [201, 201, 429])


class GuestExpiryCodeTests(ApiTestCase):
    def test_an_ended_guest_session_has_its_own_code(self):
        guest = self.post("guest/").json()
        GuestSession.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.use(guest["tokens"]["access"])
        response = self.client.post("/api/v1/matches/", {}, format="json")
        self.assertEqual((response.status_code, response.json()["code"]), (401, "guest_session_expired"))

    def test_an_expired_guest_token_has_the_same_code(self):
        from rest_framework_simplejwt.tokens import AccessToken

        token = AccessToken()
        token["kind"] = "guest"
        token["guest_id"] = str(GuestSession.objects.create().id)
        token.set_exp(lifetime=-timedelta(minutes=1))
        self.use(str(token))
        response = self.client.post("/api/v1/matches/", {}, format="json")
        self.assertEqual(response.json()["code"], "guest_session_expired")

    def test_an_expired_account_token_still_says_access_token_expired(self):
        from rest_framework_simplejwt.tokens import AccessToken

        user = User.objects.create_user(email="ann@example.com", username="ann_k", password=PASSWORD)
        token = AccessToken.for_user(user)
        token.set_exp(lifetime=-timedelta(minutes=1))
        self.use(str(token))
        self.assertEqual(self.client.get("/api/v1/users/me/").json()["code"], "access_token_expired")


class IndexFriendlyLookupTests(ApiTestCase):
    """Issue 10: no case-insensitive lookup that its LOWER() index cannot serve."""

    def test_login_sign_up_and_username_checks_never_use_upper(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as queries:
            self.sign_up(email="Ann@Example.com", username="Ann_K")
            self.client.get("/api/v1/users/username-available/", {"username": "ANN_K"})
            self.post("login/", {"email": "ANN@example.COM", "password": PASSWORD})
        sql = " ".join(q["sql"] for q in queries.captured_queries)
        self.assertNotIn("UPPER(", sql)
        self.assertIn('LOWER("users_user"."username")', sql)

    def test_mixed_case_input_still_finds_the_account(self):
        self.sign_up(email="Ann@Example.com", username="Ann_K")
        taken = self.sign_up(email="ann@example.COM", username="other").json()["code"]
        self.assertEqual(taken, "email_already_registered")
        self.assertEqual(self.sign_up(email="new@example.com", username="aNN_k").json()["code"], "username_taken")
        self.assertEqual(self.post("login/", {"email": "ANN@EXAMPLE.COM", "password": PASSWORD}).status_code, 200)

    def test_the_database_refuses_an_email_with_capitals(self):
        # v5 analysis, issue 13: the lower(email) index went; this rule is what makes the email
        # column's own unique index enough. Even a write that skips the app is refused.
        from django.db import IntegrityError, transaction

        self.sign_up()
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.update(email="Ann@example.com")
        constraints = [c.name for c in User._meta.constraints]
        self.assertIn("email_stored_lowercase", constraints)
        self.assertNotIn("unique_email_ci", constraints)

    def test_the_admin_stores_an_edited_email_in_lower_case(self):
        boss = User.objects.create_superuser(email="boss@example.com", username="boss", password=PASSWORD)
        user = User.objects.create_user(email="ann@example.com", username="ann_k", password=PASSWORD)
        self.client.force_login(boss)
        response = self.client.post(
            reverse("admin:users_user_change", args=[user.pk]),
            {
                "email": "Ann.New@Example.COM",
                "username": "ann_k",
                "is_active": "on",
                "date_joined_0": "2026-12-01",
                "date_joined_1": "10:00:00",
            },
        )
        self.assertEqual(
            response.status_code, 302, getattr(response, "context", None) and response.context["adminform"].form.errors
        )
        user.refresh_from_db()
        self.assertEqual(user.email, "ann.new@example.com")


class NetworkOfTests(SimpleTestCase):
    def test_ipv6_addresses_count_per_64_and_ipv4_as_they_are(self):
        from .throttles import network_of

        self.assertEqual(network_of("2001:db8:1:2:aaaa::1"), "2001:db8:1:2::/64")
        self.assertEqual(network_of("2001:db8:1:2:ffff::9"), "2001:db8:1:2::/64")
        self.assertEqual(network_of("::ffff:10.0.0.7"), "10.0.0.7")
        self.assertEqual(network_of("10.0.0.7"), "10.0.0.7")
        self.assertEqual(network_of(""), "")
