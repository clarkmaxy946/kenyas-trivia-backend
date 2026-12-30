#!/usr/bin/env python3
"""A load test shaped like real play (roadmap phase 5), using only the standard library.

Each simulated match is one phone: a guest session, a match, two team names, then a
status poll every 1.5 seconds (about 40 a minute) with a turn started and submitted
every 55 seconds, exactly as the app plays. When a match ends, the phone starts another.

  python loadtest/run_load.py --matches 30 --duration 180
  python loadtest/run_load.py --matches 200 --duration 180 --json loadtest/results/v5-200.json

Run the API with DEBUG off and generous limits, since every phone shares 127.0.0.1:
  THROTTLE_ANON=100000/min THROTTLE_GUEST=100000/hour THROTTLE_MATCH_CREATE=100000/hour
and a worker with STAND_IN_DELAY_SECONDS=0 so cards are ready at once.
loadtest/locustfile.py drives the same traffic with Locust when it is installed.
"""

import argparse
import http.client
import json
import random
import statistics
import threading
import time
from collections import defaultdict
from urllib.parse import urlsplit

POLL_SECONDS = 1.5
TURN_SECONDS = 55


class Phone:
    def __init__(self, base_url, stats, lock):
        parts = urlsplit(base_url)
        self.host, self.port = parts.hostname, parts.port or 80
        self.prefix = parts.path.rstrip("/")
        self.conn = None
        self.token = None
        self.last_etag = None
        self.stats, self.lock = stats, lock

    def call(self, name, method, path, body=None, extra_headers=None):
        headers = {"Content-Type": "application/json", **(extra_headers or {})}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(body).encode() if body is not None else None
        for attempt in (1, 2):  # one reconnect if the server closed the kept-alive connection
            if self.conn is None:
                self.conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
            started = time.perf_counter()
            try:
                self.conn.request(method, self.prefix + path, body=data, headers=headers)
                response = self.conn.getresponse()
                raw = response.read()
            except (OSError, http.client.HTTPException):
                self.conn.close()
                self.conn = None
                if attempt == 2:
                    self.record(name, time.perf_counter() - started, "connection_error")
                    return None, None
                continue
            elapsed = time.perf_counter() - started
            self.record(name, elapsed, response.status)
            self.last_etag = response.getheader("ETag")
            if response.status == 304:
                return 304, None
            try:
                return response.status, json.loads(raw or b"{}")
            except ValueError:
                return response.status, None

    def record(self, name, seconds, status):
        with self.lock:
            self.stats[name]["times"].append(seconds * 1000)
            self.stats[name]["status"][str(status)] += 1


def play(phone, stop_at, smart=False):
    """One phone. smart: it polls as soon as the server's poll_after_ms says, not every 1.5 s,
    and sends back the last ETag so an unchanged answer comes back as a bodiless 304."""
    status, body = phone.call("guest", "POST", "/users/guest/", {})
    if status != 201:
        return
    phone.token = body["tokens"]["access"]
    while time.monotonic() < stop_at:
        status, match = phone.call("create_match", "POST", "/matches/", {})
        if status != 201:
            time.sleep(POLL_SECONDS)
            continue
        match_id = match["id"]
        phone.call("team_names", "POST", f"/matches/{match_id}/teams/", {"names": ["Simba", "Chui"]})
        turn = None
        turn_started = 0.0
        state, etag = None, None
        while time.monotonic() < stop_at:
            wait = POLL_SECONDS
            if smart and state and state.get("poll_after_ms"):
                wait = state["poll_after_ms"] / 1000
                if turn:  # never sleep past the end of the turn
                    wait = max(0.1, min(wait, TURN_SECONDS - (time.monotonic() - turn_started)))
            time.sleep(wait)
            headers = {"If-None-Match": etag} if smart and etag else None
            status, fresh = phone.call("poll", "GET", f"/matches/{match_id}/", extra_headers=headers)
            if status == 200 and fresh is not None:
                state, etag = fresh, phone.last_etag
            elif status != 304 or state is None:
                continue
            if state["status"] in ("finished", "abandoned"):
                break
            if state["status"] == "setup_failed":
                phone.call("retry", "POST", f"/matches/{match_id}/retry/", {})
                continue
            if turn and time.monotonic() - turn_started >= TURN_SECONDS:
                done = random.randint(3, 10)
                results = [{"done": i < done, "alias_used": False} for i in range(10)]
                phone.call(
                    "submit_turn",
                    "POST",
                    f"/matches/{match_id}/turns/{turn}/submit/",
                    {"results": results, "attempt": 1, "early_finish": False},
                )
                turn = None
            elif turn is None and state["status"] == "in_progress" and state.get("next") and state.get("cards_ready"):
                status, started = phone.call("start_turn", "POST", f"/matches/{match_id}/turns/start/", {})
                if status == 201:
                    turn, turn_started = started["turn"]["id"], time.monotonic()


def percentile(sorted_values, p):
    if not sorted_values:
        return None
    k = (len(sorted_values) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8001/api/v1")
    ap.add_argument("--matches", type=int, default=30)
    ap.add_argument("--duration", type=int, default=180, help="seconds")
    ap.add_argument("--ramp", type=float, default=15, help="seconds over which the phones join")
    ap.add_argument("--json", help="also write the results to this file")
    ap.add_argument("--smart", action="store_true", help="poll as poll_after_ms says, with If-None-Match")
    args = ap.parse_args()

    stats = defaultdict(lambda: {"times": [], "status": defaultdict(int)})
    lock = threading.Lock()
    stop_at = time.monotonic() + args.duration
    threads = []
    for _ in range(args.matches):
        phone = Phone(args.url, stats, lock)
        t = threading.Thread(target=play, args=(phone, stop_at, args.smart), daemon=True)
        threads.append(t)
        t.start()
        time.sleep(args.ramp / max(1, args.matches))
    for t in threads:
        t.join(timeout=args.duration + 60)

    report = {"matches": args.matches, "duration_s": args.duration, "smart_phones": args.smart, "endpoints": {}}
    print(f"\n{args.matches} matches for {args.duration} s against {args.url}\n")
    print(f"{'endpoint':<14}{'requests':>9}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}{'max ms':>9}  statuses")
    for name in sorted(stats):
        times = sorted(stats[name]["times"])
        row = {
            "requests": len(times),
            "p50_ms": round(percentile(times, 50), 1),
            "p95_ms": round(percentile(times, 95), 1),
            "p99_ms": round(percentile(times, 99), 1),
            "max_ms": round(times[-1], 1),
            "mean_ms": round(statistics.fmean(times), 1),
            "statuses": dict(stats[name]["status"]),
        }
        report["endpoints"][name] = row
        print(
            f"{name:<14}{row['requests']:>9}{row['p50_ms']:>9}{row['p95_ms']:>9}{row['p99_ms']:>9}"
            f"{row['max_ms']:>9}  {row['statuses']}"
        )
    total = sum(r["requests"] for r in report["endpoints"].values())
    report["requests_per_second"] = round(total / args.duration, 1)
    print(f"\n{total} requests, {report['requests_per_second']} per second")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)


if __name__ == "__main__":
    main()
