#!/usr/bin/env python3
"""
Play Kenya's Trivia in the terminal against the REAL backend (no mock data).

  python play.py                                  (backend on http://127.0.0.1:8001)
  python play.py --url http://127.0.0.1:8001/api/v1

Keys during a turn (the 55-second timer is enforced by the server):
  1-9, 0     mark word 1-9 / word 10 as done (press again to undo)
  a then 1-9/0   reveal that word's alias (half points, at most 3 per card)
  Enter      end the turn early

If the game is closed mid-match, run it again: it offers to continue the match, and a turn
that was running picks up its card again (GET .../turns/{id}/card/) with the time it has left.

Only the Python standard library is used.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


def _config_dir():
    """The user's own config folder, not the shared temp folder: the saved file holds a token."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "kenyas_trivia")


SAVE_FILE = os.path.join(_config_dir(), "play.json")

TURN_SECONDS = 55
KEYS = "1234567890"  # key -> word position 0..9

if os.name == "nt":
    import msvcrt
else:
    import select


# ---------------------------------------------------------------- input
def get_key(timeout):
    """Return one key (str) or None if nothing was pressed within `timeout` seconds."""
    if os.name == "nt":
        end = time.time() + timeout
        while time.time() < end:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):  # arrow / function keys send two characters
                    msvcrt.getwch()
                    continue
                return "\n" if ch == "\r" else ch
            time.sleep(0.02)
        return None
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    return sys.stdin.read(1) if ready else None


def ask(prompt):
    return input(prompt).strip()


# ---------------------------------------------------------------- API
class Api:
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.token = None

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode())
            except Exception:
                err = {}
            raise ApiProblem(e.code, err)
        except urllib.error.URLError as e:
            sys.exit(
                f"\nCannot reach the backend at {self.base}: {e.reason}\nIs `python manage.py runserver 8001` running?"
            )


class ApiProblem(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body
        err = body.get("error", body) if isinstance(body, dict) else {}
        self.code = err.get("code") if isinstance(err, dict) else None
        self.message = err.get("message") if isinstance(err, dict) else str(body)
        super().__init__(f"{status} {self.code}: {self.message}")


# ---------------------------------------------------------------- screens
def clear():
    sys.stdout.write("\033[2J\033[H")


def scoreboard(teams):
    return "   ".join(f"{t['name']}: {t['score']}" for t in teams)


def draw_turn(turn, card, done, shown, left, teams):
    clear()
    print(f"ROUND {turn['round_number']}  |  {turn['team_name']} is describing  |  {scoreboard(teams)}")
    print(f"Time left: {max(0, int(left + 0.999)):>2}s   [1-9,0 = done]  [a + number = alias]  [Enter = end turn]\n")
    for i, w in enumerate(card):
        key = KEYS[i]
        mark = "[x]" if done[i] else "[ ]"
        alias = f"   alias: {w['alias']}" if shown[i] else ""
        print(f" {key}  {mark}  {w['word']}{alias}")
    print(f"\nAliases used: {sum(shown)}/3")
    sys.stdout.flush()


def seconds_since(iso_time):
    started = datetime.fromisoformat(iso_time.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - started).total_seconds()


def play_turn(api, match_id, teams, open_turn_id=None):
    if open_turn_id:  # a turn that was running when the game closed: fetch its card again
        started = api.call("GET", f"/matches/{match_id}/turns/{open_turn_id}/card/")
    else:
        started = api.call("POST", f"/matches/{match_id}/turns/start/")
    turn, card = started["turn"], started["card"]
    if isinstance(card, dict):  # accept either a bare list of ten words or {"words": [...]}
        card = card["words"]
    done, shown = [False] * 10, [False] * 10
    t0 = time.time()
    if open_turn_id:  # a picked-up turn only has the time it has left
        t0 -= max(0.0, seconds_since(turn["started_at"]))
    awaiting_alias = False
    early = False
    while True:
        left = TURN_SECONDS - (time.time() - t0)
        draw_turn(turn, card, done, shown, left, teams)
        if awaiting_alias:
            print("Alias for which word? (1-9, 0)")
        if left <= 0:
            break
        key = get_key(0.25)
        if key is None:
            continue
        if key == "\n":
            break
        if awaiting_alias:
            awaiting_alias = False
            if key in KEYS and not shown[KEYS.index(key)] and sum(shown) < 3:
                shown[KEYS.index(key)] = True
            continue
        if key.lower() == "a":
            awaiting_alias = True
        elif key in KEYS:
            i = KEYS.index(key)
            done[i] = not done[i]
            if all(done):
                early = time.time() - t0 < TURN_SECONDS
                break
    body = {"results": [{"done": d, "alias_used": a} for d, a in zip(done, shown)], "early_finish": early, "attempt": 1}
    try:
        result = api.call("POST", f"/matches/{match_id}/turns/{turn['id']}/submit/", body)
    except ApiProblem as e:
        clear()
        print(f"Turn not scored: {e.message}")
        input("Press Enter to continue...")
        return api.call("GET", f"/matches/{match_id}/")
    # the card flips: hints for the words the team missed
    clear()
    t = result["turn"]
    bonus = f" + {t['bonus_points']} early-finish bonus" if t["bonus_earned"] else ""
    print(f"TIME! {turn['team_name']} scored {t['points']} points ({t['word_points']} from words{bonus})\n")
    missed = [w for w, d in zip(card, done) if not d]
    if missed:
        print("Words you did not get:\n")
        for w in missed:
            print(f"  {w['word']}  (alias: {w['alias']})\n    {w['hint']}\n")
    else:
        print("You got every word!\n")
    print(scoreboard(result["match"]["teams"]))
    input("\nPress Enter to continue...")
    return result["match"]


def wait_for_cards(api, match_id):
    """Poll until the next cards are ready; the poll also keeps the match alive on the server."""
    print("Making the cards", end="", flush=True)
    while True:
        s = api.call("GET", f"/matches/{match_id}/")
        if s["status"] == "abandoned":
            forget_saved_match()
            sys.exit("\nThe match timed out. Run the game again.")
        if s["status"] == "finished" or s.get("open_turn"):
            return s
        if s["status"] == "in_progress" and (s.get("cards_ready") or not s.get("next")):
            print(" ready.")
            return s
        if s.get("cards_failed"):
            print("\nThe cards could not be made. Trying again...", end="", flush=True)
            api.call("POST", f"/matches/{match_id}/retry/")
        print(".", end="", flush=True)
        time.sleep((s.get("poll_after_ms") or 1500) / 1000)  # the server says how soon to ask again


def save_match(url, token, match_id):
    """Save the match to continue after a restart. The file can be read by its owner only."""
    os.makedirs(os.path.dirname(SAVE_FILE), mode=0o700, exist_ok=True)
    fd = os.open(SAVE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"url": url, "token": token, "match": match_id}, f)
    if os.name != "nt":
        os.chmod(SAVE_FILE, 0o600)  # in case an older file was there with wider permissions


def forget_saved_match():
    try:
        os.remove(SAVE_FILE)
    except OSError:
        pass


def saved_match(api):
    """The match this game was playing when it was closed, if it can still be continued."""
    try:
        with open(SAVE_FILE, encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return None
    if saved.get("url") != api.base:
        return None
    api.token = saved.get("token")
    try:
        status = api.call("GET", f"/matches/{saved.get('match')}/")
    except ApiProblem:
        status = None  # the guest session or the match is gone
    if not status or status["status"] in ("finished", "abandoned"):
        api.token = None
        forget_saved_match()
        return None
    return status


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8001/api/v1")
    a = ap.parse_args()
    os.system("")  # lets Windows terminals show the screen-clearing codes
    api = Api(a.url)

    print("Kenya's Trivia (real backend)\n")
    status = saved_match(api)
    if status and ask("An unfinished match was found. Continue it? [Y/n] ").lower() not in ("n", "no"):
        mid = status["id"]
        if status["status"] == "setting_up":
            t1, t2 = ask("Team 1 name: "), ask("Team 2 name: ")
            api.call("POST", f"/matches/{mid}/teams/", {"names": [t1, t2]})
        status = wait_for_cards(api, mid)
    else:
        if status:  # the player chose a new game: give the old match up
            api.call("POST", f"/matches/{status['id']}/abandon/")
        forget_saved_match()
        t1, t2 = ask("Team 1 name: "), ask("Team 2 name: ")
        api.token = api.call("POST", "/users/guest/")["tokens"]["access"]
        match = api.call("POST", "/matches/")
        mid = match["id"]
        save_match(api.base, api.token, mid)
        api.call("POST", f"/matches/{mid}/teams/", {"names": [t1, t2]})
        status = wait_for_cards(api, mid)

    while status["status"] == "in_progress":
        if status.get("open_turn"):
            print("\nA turn was still running: picking it up with the time it has left.")
            input("Press Enter to carry on...")
            try:
                status = play_turn(api, mid, status["teams"], open_turn_id=status["open_turn"]["id"])
            except ApiProblem:
                status = api.call("GET", f"/matches/{mid}/")  # it ran out meanwhile
            continue
        nxt = status.get("next")
        if not nxt or not status.get("cards_ready"):
            # Nothing to play yet: the next cards (e.g. the tiebreaker's) are still being made,
            # or the server is still settling a turn. Wait instead of declaring the match over.
            status = wait_for_cards(api, mid)
            if not status.get("next") and not status.get("open_turn") and status["status"] == "in_progress":
                time.sleep(1.5)
            continue
        clear()
        print(f"{scoreboard(status['teams'])}\n")
        print(f"Round {nxt['round_number']}: {nxt['team_name']} to describe.")
        print("The describer holds the screen; the team guesses. 55 seconds.")
        input("Press Enter to start the turn...")
        try:
            status = play_turn(api, mid, status["teams"])
        except ApiProblem as e:
            if e.code in ("cards_not_ready", "card_unavailable", "setup_failed"):
                print("The next cards are not ready yet, waiting...")
                if e.code != "cards_not_ready":
                    api.call("POST", f"/matches/{mid}/retry/")
                time.sleep(3)
                status = api.call("GET", f"/matches/{mid}/")
            else:
                raise

    forget_saved_match()
    clear()
    print("MATCH OVER\n")
    print(scoreboard(status["teams"]))
    res = status.get("result") or {}
    if res.get("reason") == "tiebreaker_cards_failed":
        print("\nIt's a draw: you were level, and the tiebreaker's cards could not be made.")
    elif res.get("is_draw"):
        print("\nIt's a draw!")
    elif res.get("winner_position"):
        w = next(t for t in status["teams"] if t["position"] == res["winner_position"])
        print(f"\n{w['name']} wins!")


if __name__ == "__main__":
    main()
