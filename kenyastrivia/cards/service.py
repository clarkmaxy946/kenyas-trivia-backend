from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from . import store
from .rules import check_card

# Whether a match still takes cards is the matches app's rule (it owns every state change,
# the setup timeout included). It registers the check here when it loads, so this app never
# imports the matches app and the dependency points one way: matches -> cards.
_match_gate = None


def register_match_gate(gate):
    """gate(match_id) locks the match row (inside the caller's transaction) and returns
    whether the match still takes cards. Called by matches.apps.MatchesConfig.ready()."""
    global _match_gate
    _match_gate = gate


def _lock_match_if_open(match_id):
    if _match_gate is None:
        raise ImproperlyConfigured("The matches app has not registered its card gate.")
    return _match_gate(match_id)


def match_takes_cards(match_id):
    """Is the match still being played or set up (and not left behind)?"""
    with transaction.atomic():
        return _lock_match_if_open(match_id)


def accept_card(match_id, round_number, position, card):
    """Check a generated card. If it is valid, store it. Returns the list of problems.

    The match row is locked while the card is checked and stored, so two workers
    filling different rounds of one match cannot both accept the same word.
    """
    with transaction.atomic():
        if not _lock_match_if_open(match_id):
            return ["the match is over, so its cards are no longer needed"]
        problems = check_card(card, store.used_words(match_id))
        if problems:
            return problems
        store.put_card(match_id, round_number, position, card)
        return []
