"""The read side of a match: everything a status poll needs, loaded once per request.

MatchState reads the match's teams, turns and stored cards once and works out the scores,
the open turn, the next step and what the phone should show from those lists. v4 asked the
database for the same turns up to 10 times per poll, in different shapes.

Nothing here writes. needs_refresh() says whether one of the lazy checks in services.py
has something to change. If it has not, a poll is answered from this state alone, without
a lock or a write (services.get_status).
"""

from django.utils import timezone

from cards.models import RoundCard
from generations.jobs import card_deadline
from generations.models import GenerationJob, JobStatus

from .flow import next_step
from .models import ROUND_1, TIEBREAKER, Match, Team, Turn
from .models import MatchStatus as S
from .models import TurnStatus as T
from .timing import TURN_SECONDS, setup_is_expired, turn_is_overdue

SETUP_STATES = {S.SETTING_UP, S.WAITING_FOR_CARDS, S.SETUP_FAILED}
ACTIVE_STATES = SETUP_STATES | {S.IN_PROGRESS}
POSITIONS = (1, 2)

# How soon the phone should ask again, so it polls less while nothing can change.
POLL_FAST_MS = 1500  # waiting for cards or for something the server decides
POLL_TURN_MS = 5000  # a turn is running: the phone keeps its own clock
POLL_IDLE_MS = 3000  # between turns, waiting for the players to press start


class JobOutcome:
    WAITING = "waiting"  # queued or running, inside its deadline
    LATE = "late"  # queued or running, past its deadline: due to be marked failed
    FAILED = "failed"
    DONE = "done"  # succeeded or cancelled
    MISSING = "missing"  # never queued


class MatchState:
    """One match with its teams, turns and stored cards, each read once."""

    def __init__(self, match):
        self.match = match
        self._jobs = {}
        self.load()

    @classmethod
    def new(cls, match):
        """A match just created: it has no teams, turns or cards yet, so nothing is read."""
        state = cls.__new__(cls)
        state.match, state.teams, state.turns, state._cards, state._jobs = match, {}, [], set(), {}
        return state

    @classmethod
    def read(cls, match_id, owner_q):
        """The caller's match without a lock, or None."""
        match = Match.objects.filter(owner_q, pk=match_id).first()
        return cls(match) if match else None

    def load(self):
        """(Re)read the teams and turns, e.g. after a lazy check changed them."""
        self.teams = {team.position: team for team in Team.objects.filter(match_id=self.match.pk)}
        by_id = {team.pk: team for team in self.teams.values()}
        self.turns = list(Turn.objects.filter(match_id=self.match.pk).order_by("started_at"))
        for turn in self.turns:
            turn.team = by_id[turn.team_id]  # no extra query per turn
        self._cards = None
        self._jobs = {}

    # ----- turns and scores -----

    @property
    def open_turn(self):
        return next((t for t in self.turns if t.status == T.IN_PROGRESS), None)

    def turn(self, turn_id):
        return next((t for t in self.turns if str(t.pk) == str(turn_id)), None)

    def scores(self):
        totals = {1: 0, 2: 0}
        for turn in self.turns:
            if turn.status == T.SUBMITTED:
                totals[turn.team.position] += turn.points
        return totals

    def tiebreaker_points(self):
        points = {1: 0, 2: 0}
        for turn in self.turns:
            if turn.status == T.SUBMITTED and turn.round_number == TIEBREAKER:
                points[turn.team.position] += turn.points
        return points

    def closed(self):
        return {(t.round_number, t.team.position) for t in self.turns if t.status != T.IN_PROGRESS}

    def next_step(self):
        return next_step(self.closed(), self.scores(), self.tiebreaker_points())

    def overdue_turns(self, now):
        return [t for t in self.turns if t.status == T.IN_PROGRESS and turn_is_overdue(t.started_at, now)]

    # ----- cards and their jobs -----

    @property
    def stored_cards(self):
        """{(round_number, position)} of every card stored for this match. One query."""
        if self._cards is None:
            self._cards = set(RoundCard.objects.filter(match_id=self.match.pk).values_list("round_number", "position"))
        return self._cards

    def forget_cards(self):
        self._cards = None

    def round_ready(self, round_number):
        return all((round_number, p) in self.stored_cards for p in POSITIONS)

    def card_ready(self, step):
        """Is the card for this turn stored? The tiebreaker only starts once both of its cards are."""
        if step.round_number == TIEBREAKER and step.position == 1:
            return self.round_ready(TIEBREAKER)
        return (step.round_number, step.position) in self.stored_cards

    def job_outcome(self, round_number, now=None):
        """What became of the round's card job, read only (services marks a late job failed)."""
        if round_number not in self._jobs:
            row = (
                GenerationJob.objects.filter(match_id=self.match.pk, round_number=round_number)
                .values_list("status", "queued_at")
                .first()
            )
            self._jobs[round_number] = row
        row = self._jobs[round_number]
        if row is None:
            return JobOutcome.MISSING
        status, queued_at = row
        if status == JobStatus.FAILED:
            return JobOutcome.FAILED
        if status in (JobStatus.PENDING, JobStatus.RUNNING):
            if queued_at < (now or timezone.now()) - card_deadline():
                return JobOutcome.LATE
            return JobOutcome.WAITING
        return JobOutcome.DONE

    def forget_jobs(self):
        self._jobs = {}

    # ----- what has to happen next -----

    def progress_action(self, now=None):
        """After the turns close: what the match itself must do now, if anything.

        "finish": the game is decided (or level after the tiebreaker).
        "queue_tiebreaker": level after two rounds, and its cards were never asked for.
        "tiebreaker_failed": its cards could not be made and nobody has played it yet.
        """
        if self.match.status != S.IN_PROGRESS or self.open_turn:
            return None
        step = self.next_step()
        if step.kind == "finished":
            return "finish"
        if step.round_number == TIEBREAKER:
            outcome = self.job_outcome(TIEBREAKER, now)
            if outcome == JobOutcome.MISSING:
                return "queue_tiebreaker"
            if step.position == 1 and not self.card_ready(step) and outcome in (JobOutcome.FAILED, JobOutcome.LATE):
                return "tiebreaker_failed"
        return None

    def needs_refresh(self, now):
        """Does one of the lazy checks (services._refresh) have something to change?

        Read only. A poll that gets False here is answered without a lock or a write.
        """
        match = self.match
        if match.status in SETUP_STATES:
            if setup_is_expired(match.last_seen, now):
                return True
            if self.round_ready(ROUND_1):
                return match.status in (S.SETUP_FAILED, S.WAITING_FOR_CARDS)
            if match.status in (S.SETTING_UP, S.WAITING_FOR_CARDS):
                return self.job_outcome(ROUND_1, now) in (JobOutcome.FAILED, JobOutcome.LATE)
            return False
        if match.status != S.IN_PROGRESS:
            return False
        if self.overdue_turns(now):
            return True
        if self.progress_action(now):
            return True
        step = self.next_step()
        # The next round's job ran past its deadline: it is due to be marked failed.
        return (
            not self.open_turn
            and step.kind == "turn"
            and not self.card_ready(step)
            and self.job_outcome(step.round_number, now) == JobOutcome.LATE
        )

    # ----- what the phone is sent -----

    def payload(self, now=None):
        match = self.match
        scores = self.scores()
        payload = {
            "id": str(match.id),
            "status": match.status,
            "teams": [{"position": p, "name": t.name, "score": scores[p]} for p, t in sorted(self.teams.items())],
            "open_turn": None,
            "next": None,
            "cards_ready": False,
            "cards_failed": False,  # true: the cards could not be made; offer "Try again" (retry)
            "result": None,
            "poll_after_ms": None,  # null: nothing more will change, stop polling
        }

        open_turn = self.open_turn
        if open_turn:
            payload["open_turn"] = {
                "id": str(open_turn.id),
                "round_number": open_turn.round_number,
                "team_position": open_turn.team.position,
                "started_at": open_turn.started_at,
            }

        if match.status in SETUP_STATES:
            payload["cards_ready"] = self.round_ready(ROUND_1)
            payload["cards_failed"] = match.status == S.SETUP_FAILED
            # Fast only while round 1's cards are still awaited. With them made, the server is
            # waiting for the players to type team names (v5 analysis, reading note 3).
            payload["poll_after_ms"] = POLL_IDLE_MS if payload["cards_ready"] else POLL_FAST_MS
        elif match.status == S.IN_PROGRESS and self.teams:
            step = self.next_step()
            if step.kind == "turn":
                payload["next"] = {
                    "team_position": step.position,
                    "team_name": self.teams[step.position].name,
                    "round_number": step.round_number,
                }
                payload["cards_ready"] = self.card_ready(step)
                if not payload["cards_ready"] and not open_turn:
                    payload["cards_failed"] = self.job_outcome(step.round_number, now) == JobOutcome.FAILED
            if open_turn:
                payload["poll_after_ms"] = POLL_TURN_MS
            elif payload["cards_ready"]:
                payload["poll_after_ms"] = POLL_IDLE_MS
            else:
                payload["poll_after_ms"] = POLL_FAST_MS
        elif match.status == S.FINISHED:
            winner = next((t for t in self.teams.values() if t.pk == match.winner_id), None)
            payload["result"] = {
                "is_draw": match.is_draw,
                "winner_position": winner.position if winner else None,
                # "tiebreaker_cards_failed": level after two rounds, and the tiebreaker's cards
                # could not be made, so the tie stood. Tell the players why.
                "reason": match.finish_reason or None,
            }
        return payload

    def turn_payload(self, turn):
        return {
            "turn": {
                "id": str(turn.id),
                "status": turn.status,
                "round_number": turn.round_number,
                "team_position": turn.team.position,
                "points": turn.points,
                "word_points": turn.word_points,
                "bonus_points": turn.bonus_points,
                "bonus_earned": turn.bonus_points > 0,
            },
            "match": self.payload(),
        }


def open_turn_payload(turn, card):
    return {
        "turn": {
            "id": str(turn.id),
            "round_number": turn.round_number,
            "team_position": turn.team.position,
            "team_name": turn.team.name,
            "seconds": TURN_SECONDS,
            "started_at": turn.started_at,
        },
        "card": card,
    }
