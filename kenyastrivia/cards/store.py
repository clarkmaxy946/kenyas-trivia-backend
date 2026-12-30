"""Where accepted cards are kept: the RoundCard table, one row per team per round."""

from .models import RoundCard
from .rules import normalize

POSITIONS = (1, 2)


def put_card(match_id, round_number, position, card):
    """Store a card. A card already stored for that slot is kept (cards are never replaced)."""
    RoundCard.objects.get_or_create(
        match_id=match_id, round_number=round_number, position=position, defaults={"words": card}
    )


def get_card(match_id, round_number, position):
    return (
        RoundCard.objects.filter(match_id=match_id, round_number=round_number, position=position)
        .values_list("words", flat=True)
        .first()
    )


def round_is_ready(match_id, round_number):
    stored = RoundCard.objects.filter(match_id=match_id, round_number=round_number).count()
    return stored == len(POSITIONS)


def used_words(match_id):
    """The normalised words of every card stored for this match."""
    words = set()
    for card in RoundCard.objects.filter(match_id=match_id).values_list("words", flat=True):
        words.update(normalize(entry["word"]) for entry in card)
    return words


def forget_match(match_id):
    """A finished or abandoned match no longer needs its cards."""
    RoundCard.objects.filter(match_id=match_id).delete()
