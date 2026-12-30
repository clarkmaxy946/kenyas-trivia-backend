"""The operations behind the match endpoints (the write side).

Reading a match and building what the phone is sent lives in state.py. Here every change
runs under a row lock on the match, after the lazy checks (_refresh): nothing runs on a
timer. A status poll with nothing due is answered from state.py alone (get_status).
"""

from contextlib import contextmanager
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.utils import timezone

from cards import store
from generations.jobs import fail_overdue_job, queue_round, requeue_round, round_has_failed
from kenyastrivia.errors import ApiError
from users.models import GuestSession

from .models import ROUND_1, ROUND_2, TIEBREAKER, FinishReason, Match, Team, Turn
from .models import MatchStatus as S
from .models import TurnStatus as T
from .scoring import InvalidSubmission, score_turn
from .state import ACTIVE_STATES, SETUP_STATES, JobOutcome, MatchState, open_turn_payload
from .states import transition
from .timing import early_finish_possible, setup_is_expired, submission_allowed

ACTIVE_VALUES = {s.value for s in ACTIVE_STATES}
CLOSED_STATES = {S.FINISHED, S.ABANDONED}
RESUME_WINDOW = timedelta(hours=3)
HISTORY_PAGE_SIZE = 20
MAX_PLAYING_MATCHES = 3  # matches in progress at once, per player
TEAM_NAME_MAX_LENGTH = Team._meta.get_field("name").max_length
# A poll records that the phone is still there at most this often, so most polls write nothing.
# Well under the 1-minute setup timeout, which is the shortest rule that reads last_seen.
LAST_SEEN_EVERY = timedelta(seconds=15)


# ---------- who owns the match ----------


def _is_guest(user):
    return getattr(user, "is_guest", False)


def _owner_kwargs(user):
    return {"guest_id": user.id} if _is_guest(user) else {"user": user}


def _owner_q(user):
    return Q(guest_id=user.id) if _is_guest(user) else Q(user=user)


def _lock_owner(user):
    """Lock the player's own row. It always exists, so two requests for one player queue here.
    Always taken before any match row, never after one."""
    model = GuestSession if _is_guest(user) else get_user_model()
    model.objects.select_for_update().filter(pk=user.pk).first()


def _locked_match(user, match_id):
    """Fetch one of the caller's matches and lock it. Call inside transaction.atomic()."""
    try:
        return Match.objects.select_for_update().get(_owner_q(user), pk=match_id)
    except (Match.DoesNotExist, ValueError, DjangoValidationError):
        raise ApiError("match_not_found", "Match not found.", 404)


@contextmanager
def _open_match(user, match_id):
    """Lock one of the caller's matches, run the lazy checks, and yield its MatchState.

    An ApiError raised inside the block is raised again only after the transaction
    commits, so what the lazy checks changed (an abandoned turn, a finished match, ...)
    is kept. Code inside the block must therefore raise before writing anything it does
    not want saved. A call on an active match counts as the phone being there.
    """
    error = None
    with transaction.atomic():
        now = timezone.now()
        state = MatchState(_locked_match(user, match_id))
        _refresh(state, now)
        try:
            yield state
        except ApiError as exc:
            error = exc
        if state.match.status in ACTIVE_STATES:
            _seen(state.match, now)
    if error is not None:
        raise error


def _seen(match, now):
    match.last_seen = now
    match.save(update_fields=["last_seen"])


# ---------- the lazy checks ----------


def _finish(state, winner_position, reason):
    match = state.match
    if winner_position is None:
        match.is_draw = True
    else:
        match.winner = state.teams[winner_position]
    match.finish_reason = reason
    transition(match, S.FINISHED, also=["is_draw", "winner", "finish_reason"])
    store.forget_match(match.id)


def _abandon_idle_setup(match):
    transition(match, S.ABANDONED)
    store.forget_match(match.id)


def _resolve_progress(state, now):
    """After turns close: finish the match if the game is over (or the tiebreaker cannot be made)."""
    action = state.progress_action(now)
    if action == "finish":
        step = state.next_step()
        reason = FinishReason.DECIDED if step.winner_position else FinishReason.DRAW
        _finish(state, step.winner_position, reason)
    elif action == "queue_tiebreaker":
        # Level after two rounds: only now are the tiebreaker cards needed.
        queue_round(state.match.id, TIEBREAKER)
        state.forget_jobs()
    elif action == "tiebreaker_failed" and round_has_failed(state.match.id, TIEBREAKER):
        # The tiebreaker cards failed after the retries and nobody has played it yet: the tie
        # stands, and the result says why. Once team 1 has played the tiebreaker, a missing
        # card for team 2 is retried instead.
        _finish(state, None, FinishReason.TIEBREAKER_CARDS_FAILED)


def _refresh(state, now):
    """The lazy checks, run under the match lock. Nothing runs on a timer.

    state.MatchState.needs_refresh() is the read-only twin of this function: keep them in step.
    """
    match = state.match
    if match.status in SETUP_STATES and setup_is_expired(match.last_seen, now):
        _abandon_idle_setup(match)
        return

    if match.status == S.IN_PROGRESS:
        for turn in state.overdue_turns(now):
            turn.status = T.ABANDONED
            turn.submitted_at = now
            turn.save(update_fields=["status", "submitted_at"])

    round_one_ready = match.status in SETUP_STATES and state.round_ready(ROUND_1)
    if match.status == S.SETUP_FAILED and round_one_ready:
        # The cards arrived after the deadline had failed the round: carry on without a retry.
        transition(match, S.WAITING_FOR_CARDS if state.teams else S.SETTING_UP)

    if match.status == S.WAITING_FOR_CARDS and round_one_ready:
        transition(match, S.IN_PROGRESS)
    elif match.status in (S.SETTING_UP, S.WAITING_FOR_CARDS) and not round_one_ready:
        if state.job_outcome(ROUND_1, now) in (JobOutcome.FAILED, JobOutcome.LATE):
            round_has_failed(match.id, ROUND_1)  # marks a late job failed
            state.forget_jobs()
            transition(match, S.SETUP_FAILED)

    _resolve_progress(state, now)

    if match.status == S.IN_PROGRESS and not state.open_turn:
        step = state.next_step()
        if step.kind == "turn" and not state.card_ready(step):
            if state.job_outcome(step.round_number, now) == JobOutcome.LATE:
                round_has_failed(match.id, step.round_number)  # marks it failed
                state.forget_jobs()


def lock_match_for_cards(match_id):
    """May a card be stored for this match now? Locks the match row; call inside a transaction.

    The cards app asks this (through cards.service.register_match_gate) before it stores a
    card or the worker calls the model, so the setup timeout has one owner: this app. A match
    left in setup past it is abandoned here, exactly as its owner's next call would do.
    """
    match = Match.objects.select_for_update().filter(pk=match_id).first()
    if match is None or match.status in CLOSED_STATES:
        return False
    if match.status in SETUP_STATES and setup_is_expired(match.last_seen, timezone.now()):
        _abandon_idle_setup(match)
        return False
    return True


# ---------- the operations behind the endpoints ----------


def create_match(user):
    """Start a new match.

    The player's row is locked first, so two creates at the same moment queue up and the
    second finds the first; a partial unique constraint (one_setup_match_per_*) backs that
    up in the database. A match of this player that was just created and has no team names
    yet is returned instead of a new one, so a double tap does not throw the first away.
    Other matches still being set up, however old, are abandoned (the player started again),
    and a player can only have a few matches in progress at once. These limits keep one
    caller from queueing endless card generation.
    """
    now = timezone.now()
    cutoff = now - RESUME_WINDOW
    error = None
    with transaction.atomic():
        _lock_owner(user)
        playing = 0
        fresh = None
        others = (
            Match.objects.select_for_update()
            .filter(_owner_q(user), status__in=ACTIVE_STATES)
            .filter(Q(last_seen__gte=cutoff) | Q(status__in=SETUP_STATES))
            .order_by("-created_at")
        )
        for other in others:
            state = MatchState(other)
            _refresh(state, now)
            if other.status == S.SETTING_UP and fresh is None:
                fresh = state  # the newest one still waiting for names: hand it back
            elif other.status in SETUP_STATES:
                _abandon_idle_setup(other)
            elif other.status == S.IN_PROGRESS:
                playing += 1

        if fresh is not None:
            state = fresh
            _seen(state.match, now)
        elif playing >= MAX_PLAYING_MATCHES:
            error = ApiError(
                "too_many_matches",
                "Finish or abandon one of your unfinished matches before starting another.",
                409,
            )
        else:
            try:
                with transaction.atomic():  # a savepoint: the constraint is the last line of defence
                    match = Match.objects.create(last_seen=now, **_owner_kwargs(user))
            except IntegrityError:
                state = MatchState(Match.objects.get(_owner_q(user), status=S.SETTING_UP))
            else:
                queue_round(match.id, ROUND_1)
                state = MatchState.new(match)

    if error is not None:
        raise error  # after the commit, so the matches left behind stay abandoned
    return state.payload()


def get_status(user, match_id):
    """The status poll, nearly all of the API's traffic.

    It reads the match once, without a lock. Only if a lazy check has something to change
    (a turn ran out of time, the cards arrived, ...) does it lock the match and run them.
    Otherwise it writes nothing, except that it notes the phone is still there at most
    every LAST_SEEN_EVERY.
    """
    now = timezone.now()
    state = MatchState.read(match_id, _owner_q(user)) if _is_uuid(match_id) else None
    if state is None:
        raise ApiError("match_not_found", "Match not found.", 404)
    if state.needs_refresh(now):
        with _open_match(user, match_id) as locked:
            return locked.payload(now)
    match = state.match
    if match.status in ACTIVE_STATES and now - match.last_seen >= LAST_SEEN_EVERY:
        Match.objects.filter(pk=match.pk).update(last_seen=now)
    return state.payload(now)


def _is_uuid(value):
    try:
        Match._meta.pk.to_python(value)
        return True
    except DjangoValidationError:
        return False


def _clean_names(names):
    if not isinstance(names, list) or len(names) != 2:
        raise ApiError("team_name_missing", "Enter a name for both teams.", 400)
    cleaned = [n.strip() if isinstance(n, str) else "" for n in names]
    if not all(cleaned):
        raise ApiError("team_name_missing", "Enter a name for both teams.", 400)
    if any(len(n) > TEAM_NAME_MAX_LENGTH for n in cleaned):
        raise ApiError("team_name_too_long", "Team names are too long.", 400)
    if cleaned[0].casefold() == cleaned[1].casefold():
        raise ApiError("team_names_same", "The two teams need different names.", 400)
    return cleaned


def submit_team_names(user, match_id, names):
    cleaned = _clean_names(names)  # the name entered first plays first
    with _open_match(user, match_id) as state:
        match = state.match
        if match.status == S.ABANDONED:
            raise ApiError("setup_expired", "This match timed out. Start a new one.", 410)
        if state.teams or match.status not in (S.SETTING_UP, S.SETUP_FAILED):
            raise ApiError("wrong_state", "Team names cannot be entered now.", 409)
        if match.status == S.SETUP_FAILED:
            raise ApiError("setup_failed", "The cards could not be made. Try again.", 409)

        Team.objects.bulk_create([Team(match=match, position=p, name=name) for p, name in enumerate(cleaned, start=1)])
        state.load()
        transition(match, S.IN_PROGRESS if state.round_ready(ROUND_1) else S.WAITING_FOR_CARDS)
        return state.payload()


def retry(user, match_id):
    with _open_match(user, match_id) as state:
        match = state.match
        if match.status == S.ABANDONED:
            raise ApiError("setup_expired", "This match timed out. Start a new one.", 410)

        if match.status == S.SETUP_FAILED:
            requeue_round(match.id, ROUND_1)
            transition(match, S.WAITING_FOR_CARDS if state.teams else S.SETTING_UP)
            state.forget_jobs()
            return state.payload()

        if match.status == S.IN_PROGRESS and not state.open_turn:
            step = state.next_step()
            if step.kind == "turn" and not state.card_ready(step):
                requeue_round(match.id, step.round_number)
                state.forget_jobs()
                return state.payload()

        raise ApiError("match_not_failed", "Nothing needs retrying.", 409)


def abandon(user, match_id):
    """The player gives up a match. It no longer counts towards the limit on open matches."""
    with _open_match(user, match_id) as state:
        match = state.match
        if match.status == S.FINISHED:
            raise ApiError("match_not_playable", "This match is already over.", 409)
        if match.status != S.ABANDONED:
            now = timezone.now()
            for turn in state.turns:
                if turn.status == T.IN_PROGRESS:
                    turn.status = T.ABANDONED
                    turn.submitted_at = now
                    turn.save(update_fields=["status", "submitted_at"])
            transition(match, S.ABANDONED)
            store.forget_match(match.id)  # pending card jobs are cancelled by the worker
        return state.payload()


def _cards_error(state, round_number):
    # The job as this request already read it (v5 analysis, reading note 4: it was read twice).
    outcome = state.job_outcome(round_number)
    if outcome == JobOutcome.WAITING:
        return ApiError("cards_not_ready", "The cards are still being made.", 409)
    if outcome == JobOutcome.LATE and not state.round_ready(round_number):
        fail_overdue_job(state.match.id, round_number)  # past its deadline: failed, so retry can requeue it
    return ApiError("card_unavailable", "The cards are no longer available. Try again.", 410)


def start_turn(user, match_id):
    with _open_match(user, match_id) as state:
        match = state.match
        if match.status != S.IN_PROGRESS:
            if match.status == S.WAITING_FOR_CARDS:
                raise ApiError("cards_not_ready", "The cards are still being made.", 409)
            if match.status == S.SETUP_FAILED:
                raise ApiError("setup_failed", "The cards could not be made. Try again.", 409)
            if match.status == S.SETTING_UP:
                raise ApiError("wrong_state", "Enter the team names first.", 409)
            raise ApiError("match_not_playable", "This match is over.", 409)

        if state.open_turn:
            raise ApiError("turn_already_open", "A turn is already running.", 409)

        step = state.next_step()
        if step.kind != "turn":
            raise ApiError("match_not_playable", "This match is over.", 409)

        if not state.card_ready(step):
            raise _cards_error(state, step.round_number)
        card = store.get_card(match.id, step.round_number, step.position)

        team = state.teams[step.position]
        try:
            with transaction.atomic():  # a savepoint, so a clash cannot spoil the outer transaction
                turn = Turn.objects.create(
                    match=match, team=team, round_number=step.round_number, started_at=timezone.now()
                )
        except IntegrityError:
            raise ApiError("turn_already_open", "A turn is already running.", 409)
        state.turns.append(turn)

        # Round 2's cards are made while round 1 is played. The tiebreaker's are only
        # asked for once round 2 ends level (see _resolve_progress).
        if step.position == 1 and step.round_number == ROUND_1:
            queue_round(match.id, ROUND_2)

        return open_turn_payload(turn, card)


def get_turn_card(user, match_id, turn_id):
    """The card of a turn that is still open, so the app can carry on after a crash or restart."""
    with _open_match(user, match_id) as state:
        turn = state.turn(turn_id)
        if turn is None:
            raise ApiError("turn_not_found", "Turn not found.", 404)
        if turn.status != T.IN_PROGRESS:
            raise ApiError("turn_closed", "That turn is over.", 409)
        card = store.get_card(state.match.id, turn.round_number, turn.team.position)
        if card is None:
            raise ApiError("card_unavailable", "The card is no longer available.", 410)
        return open_turn_payload(turn, card)


def _parse_submission(data):
    bad = lambda text: ApiError("invalid_submission", text, 400)
    if not isinstance(data, dict):
        raise bad("Send a JSON object.")
    results = data.get("results")
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise bad("results must be a list with one entry for each of the ten words.")
    attempt = data.get("attempt", 1)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise bad("attempt must be a whole number, 1 or more.")
    early_finish = data.get("early_finish", False)
    if not isinstance(early_finish, bool):
        raise bad("early_finish must be true or false.")

    done = [r.get("done") for r in results]
    alias_used = [r.get("alias_used") for r in results]
    try:
        outcome = score_turn(done, alias_used, early_finish)
    except InvalidSubmission as exc:
        raise bad(str(exc))
    return done, alias_used, attempt, outcome


def submit_turn(user, match_id, turn_id, data):
    """Score a turn. The lazy checks are not run first on purpose: a turn the checks would
    call overdue may still be submitted as a retry (matches/timing.py)."""
    done, alias_used, attempt, outcome = _parse_submission(data)

    with transaction.atomic():
        now = timezone.now()
        state = MatchState(_locked_match(user, match_id))
        turn = state.turn(turn_id)
        if turn is None:
            raise ApiError("turn_not_found", "Turn not found.", 404)

        if turn.status == T.SUBMITTED:
            return state.turn_payload(turn)  # a repeat of a submission: return the stored result
        if turn.status == T.ABANDONED:
            raise ApiError("turn_time_expired", "That turn ran out of time and scored 0.", 409)

        # The phone says whether this is a retry (attempt 2 or more), which gives it up to two
        # minutes. Trusting it is a recorded decision: docs/adr/0003-trust-the-phones-attempt-number.md.
        late = not submission_allowed(turn.started_at, now, attempt)
        if late:
            turn.status = T.ABANDONED
            turn.submitted_at = now
            turn.save(update_fields=["status", "submitted_at"])
        else:
            turn.results = [{"done": d, "alias_used": a} for d, a in zip(done, alias_used)]
            turn.word_points = outcome["word_points"]
            # The early-finish bonus is only given if the server's own clock agrees it was early.
            turn.bonus_points = outcome["bonus"] if early_finish_possible(turn.started_at, now) else 0
            turn.status = T.SUBMITTED
            turn.submitted_at = now
            turn.save(update_fields=["results", "word_points", "bonus_points", "status", "submitted_at"])
        _resolve_progress(state, now)
        state.match.last_seen = now
        state.match.save(update_fields=["last_seen", "updated_at"])
        payload = None if late else state.turn_payload(turn)

    if late:  # raised after the commit, so the turn stays abandoned
        raise ApiError("turn_time_expired", "That turn ran out of time and scored 0.", 409)
    return payload


def resumable_matches(user, now):
    """The ids of the player's most recent unfinished matches, newest first. One function, so
    loadtest/explain_queries.py measures exactly the query the app runs."""
    return (
        Match.objects.filter(_owner_q(user), status__in=ACTIVE_STATES, last_seen__gte=now - RESUME_WINDOW)
        .order_by("-last_seen")
        .values_list("id", flat=True)[:5]
    )


def resume(user):
    ids = list(resumable_matches(user, timezone.now()))
    for match_id in ids:
        payload = get_status(user, match_id)
        if payload["status"] in ACTIVE_VALUES:
            return payload
    raise ApiError("no_match_to_resume", "There is no unfinished match to continue.", 404)


def history(user, page=1):
    queryset = (
        Match.objects.filter(user=user, status=S.FINISHED)
        .order_by("-finished_at")
        .select_related("winner")
        .prefetch_related(
            "teams",
            Prefetch(
                "turns",
                queryset=Turn.objects.filter(status=T.SUBMITTED).select_related("team"),
                to_attr="scored_turns",
            ),
        )
    )
    total = queryset.count()
    start = (page - 1) * HISTORY_PAGE_SIZE
    results = []
    for match in queryset[start : start + HISTORY_PAGE_SIZE]:
        scores = {1: 0, 2: 0}
        for turn in match.scored_turns:
            scores[turn.team.position] += turn.points
        results.append(
            {
                "id": str(match.id),
                "finished_at": match.finished_at,
                "teams": [
                    {"position": t.position, "name": t.name, "score": scores[t.position]} for t in match.teams.all()
                ],
                "is_draw": match.is_draw,
                "winner_position": match.winner.position if match.winner_id else None,
                "reason": match.finish_reason or None,
            }
        )
    return {"count": total, "page": page, "page_size": HISTORY_PAGE_SIZE, "results": results}
