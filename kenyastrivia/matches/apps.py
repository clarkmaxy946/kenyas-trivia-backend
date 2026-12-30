from django.apps import AppConfig


class MatchesConfig(AppConfig):
    name = 'matches'

    def ready(self):
        from cards.service import register_match_gate

        from .services import lock_match_for_cards

        register_match_gate(lock_match_for_cards)
