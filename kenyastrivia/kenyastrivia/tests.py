import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from .health import WORKER_HEARTBEAT_KEY

PROJECT = Path(__file__).resolve().parent.parent


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class HealthTests(TestCase):
    def test_health_reports_the_database_the_cache_the_queue_and_the_worker(self):
        cache.delete(WORKER_HEARTBEAT_KEY)
        body = self.client.get("/health/").json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual((body["database"], body["cache"]), ("ok", "ok"))
        self.assertEqual((body["pending_jobs"], body["oldest_pending_seconds"]), (0, 0))
        self.assertIsNone(body["worker_last_seen_seconds"])  # no worker has checked in

    def test_only_this_machine_gets_an_answer(self):
        # v5 analysis, issue 11: the queue and the worker's state are not for the internet.
        self.assertEqual(self.client.get("/health/", REMOTE_ADDR="::1").status_code, 200)
        for outside in ("10.0.0.7", "192.168.1.20", "2001:db8::1", "not-an-address"):
            with self.assertNumQueries(0):
                response = self.client.get("/health/", REMOTE_ADDR=outside)
            self.assertEqual((response.status_code, response.content), (404, b""), outside)

    def test_a_made_up_forwarded_header_does_not_get_in(self):
        response = self.client.get("/health/", REMOTE_ADDR="10.0.0.7", HTTP_X_FORWARDED_FOR="127.0.0.1")
        self.assertEqual(response.status_code, 404)

    def test_the_probe_writes_nothing(self):
        with patch.object(cache, "set") as cache_set:
            self.assertEqual(self.client.get("/health/").status_code, 200)
        cache_set.assert_not_called()


class DebugGuardTests(SimpleTestCase):
    """Issue 3: DEBUG can only be on while nothing beyond this machine is allowed in."""

    def load_settings(self, debug, hosts):
        env = {**os.environ, "DEBUG": debug, "ALLOWED_HOSTS": hosts, "DJANGO_SETTINGS_MODULE": "kenyastrivia.settings"}
        return subprocess.run(
            [sys.executable, "-c", "import django; django.setup()"],
            cwd=PROJECT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_debug_with_a_real_network_address_refuses_to_start(self):
        result = self.load_settings("True", "localhost,192.168.1.20")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DEBUG is on while ALLOWED_HOSTS lets other machines in (192.168.1.20)", result.stderr)

    def test_debug_on_this_machine_only_is_allowed(self):
        self.assertEqual(self.load_settings("True", "localhost,127.0.0.1,[::1],10.0.2.2").returncode, 0)

    def test_without_debug_any_host_is_allowed(self):
        self.assertEqual(self.load_settings("False", "trivia.example.com,192.168.1.20").returncode, 0)
