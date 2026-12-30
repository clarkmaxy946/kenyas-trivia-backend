"""The same traffic as run_load.py, for Locust (pip install -r kenyastrivia/requirements-dev.txt).

One Locust user is one phone playing one match after another: a status poll as often as the
server's poll_after_ms says (1.5 s while cards are made, 5 s during a turn), with the last
ETag sent back, and a turn started and submitted every 55 seconds.

  locust -f loadtest/locustfile.py --host http://localhost --users 30 --spawn-rate 2
  locust -f loadtest/locustfile.py --host http://localhost --users 200 --spawn-rate 10 \
         --headless --run-time 3m --csv loadtest/results/locust-200

Locust reports p50, p95 and p99 per endpoint. Point --host at the docker-compose stack (Caddy on
port 80) with THROTTLE_ANON, THROTTLE_GUEST and THROTTLE_MATCH_CREATE raised, since every
simulated phone comes from one address.
"""

import random
import time

from locust import HttpUser, between, task

API = "/api/v1"
TURN_SECONDS = 55


class Phone(HttpUser):
    wait_time = between(0, 0)  # play() paces itself from poll_after_ms

    def on_start(self):
        response = self.client.post(f"{API}/users/guest/", json={}, name="guest")
        self.client.headers["Authorization"] = f"Bearer {response.json()['tokens']['access']}"
        self.match_id = None

    def new_match(self):
        match = self.client.post(f"{API}/matches/", json={}, name="create_match").json()
        self.match_id = match["id"]
        self.client.post(f"{API}/matches/{self.match_id}/teams/", json={"names": ["Simba", "Chui"]}, name="team_names")
        self.state, self.etag, self.turn, self.turn_started = None, None, None, 0.0

    @task
    def play(self):
        if self.match_id is None:
            self.new_match()
        wait = (self.state or {}).get("poll_after_ms") or 1500
        time.sleep(wait / 1000)
        headers = {"If-None-Match": self.etag} if self.etag else {}
        response = self.client.get(f"{API}/matches/{self.match_id}/", headers=headers, name="poll")
        if response.status_code == 200:
            self.state, self.etag = response.json(), response.headers.get("ETag")
        state = self.state or {}
        if state.get("status") in ("finished", "abandoned"):
            self.match_id = None
            return
        if state.get("status") == "setup_failed":
            self.client.post(f"{API}/matches/{self.match_id}/retry/", json={}, name="retry")
            return
        if self.turn and time.monotonic() - self.turn_started >= TURN_SECONDS:
            done = random.randint(3, 10)
            results = [{"done": i < done, "alias_used": False} for i in range(10)]
            self.client.post(
                f"{API}/matches/{self.match_id}/turns/{self.turn}/submit/",
                json={"results": results, "attempt": 1, "early_finish": False},
                name="submit_turn",
            )
            self.turn = None
        elif not self.turn and state.get("status") == "in_progress" and state.get("next") and state.get("cards_ready"):
            response = self.client.post(f"{API}/matches/{self.match_id}/turns/start/", json={}, name="start_turn")
            if response.status_code == 201:
                self.turn, self.turn_started = response.json()["turn"]["id"], time.monotonic()
