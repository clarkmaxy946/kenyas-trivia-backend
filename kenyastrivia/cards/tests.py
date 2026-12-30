import uuid

from django.test import SimpleTestCase, TestCase

from matches.models import Match
from users.models import GuestSession

from . import store
from .models import RoundCard
from .rules import check_card
from .service import accept_card

HINT = "A short hint that is long enough to pass."


def make_card(prefix):
    return [{"word": f"Word {prefix}{i}", "alias": f"clue{prefix}{i}", "hint": HINT} for i in range(10)]


class CheckCardTests(SimpleTestCase):
    def test_a_good_card_has_no_problems(self):
        self.assertEqual(check_card(make_card("a")), [])

    def test_wrong_size_is_rejected(self):
        self.assertTrue(check_card(make_card("a")[:9]))

    def test_multi_word_alias_is_rejected(self):
        card = make_card("a")
        card[0]["alias"] = "two words"
        self.assertTrue(check_card(card))

    def test_alias_equal_to_the_word_is_rejected(self):
        card = make_card("a")
        card[0] = {"word": "Mboya", "alias": "mboya", "hint": HINT}
        self.assertTrue(check_card(card))

    def test_alias_equal_to_part_of_the_word_is_rejected(self):
        card = make_card("a")
        card[0] = {"word": "Jomo Kenyatta", "alias": "Kenyatta", "hint": HINT}
        self.assertTrue(check_card(card))

    def test_missing_hint_is_rejected(self):
        card = make_card("a")
        card[0]["hint"] = ""
        self.assertTrue(check_card(card))

    def test_repeat_within_the_card_is_rejected(self):
        card = make_card("a")
        card[1]["word"] = card[0]["word"].upper()
        self.assertTrue(check_card(card))

    def test_word_used_earlier_in_the_match_is_rejected(self):
        card = make_card("a")
        self.assertTrue(check_card(card, used_words={"word a0"}))


class StoreTests(TestCase):
    def setUp(self):
        self.guest = GuestSession.objects.create()
        self.match_id = self.new_match()

    def new_match(self):
        return Match.objects.create(guest=self.guest).id

    def test_a_valid_card_is_stored_and_the_round_becomes_ready(self):
        self.assertEqual(accept_card(self.match_id, 1, 1, make_card("a")), [])
        self.assertFalse(store.round_is_ready(self.match_id, 1))
        self.assertEqual(accept_card(self.match_id, 1, 2, make_card("b")), [])
        self.assertTrue(store.round_is_ready(self.match_id, 1))

    def test_an_invalid_card_is_not_stored(self):
        bad = make_card("a")
        bad[0]["hint"] = ""
        self.assertTrue(accept_card(self.match_id, 1, 1, bad))
        self.assertIsNone(store.get_card(self.match_id, 1, 1))

    def test_a_word_cannot_come_back_in_a_later_round(self):
        accept_card(self.match_id, 1, 1, make_card("a"))
        again = make_card("c")
        again[0]["word"] = "word a0"
        self.assertTrue(accept_card(self.match_id, 2, 1, again))

    def test_forget_match_clears_everything(self):
        accept_card(self.match_id, 1, 1, make_card("a"))
        store.forget_match(self.match_id)
        self.assertIsNone(store.get_card(self.match_id, 1, 1))
        self.assertEqual(store.used_words(self.match_id), set())

    def test_cards_are_refused_for_a_finished_or_missing_match(self):
        Match.objects.filter(pk=self.match_id).update(status="finished")
        self.assertTrue(accept_card(self.match_id, 1, 1, make_card("a")))
        self.assertIsNone(store.get_card(self.match_id, 1, 1))
        self.assertTrue(accept_card(uuid.uuid4(), 1, 1, make_card("a")))

    def test_cards_survive_many_other_matches(self):
        """The old cache dropped live cards once it held 300 entries; the table never does."""
        accept_card(self.match_id, 1, 1, make_card("a"))
        accept_card(self.match_id, 1, 2, make_card("b"))
        for _ in range(200):
            # In progress: a player may only have one match waiting for team names.
            other = Match.objects.create(guest=self.guest, status="in_progress").id
            store.put_card(other, 1, 1, make_card("x"))
            store.put_card(other, 1, 2, make_card("y"))
        self.assertTrue(store.round_is_ready(self.match_id, 1))

    def test_cards_go_with_their_match(self):
        accept_card(self.match_id, 1, 1, make_card("a"))
        Match.objects.filter(pk=self.match_id).delete()
        self.assertFalse(RoundCard.objects.exists())
