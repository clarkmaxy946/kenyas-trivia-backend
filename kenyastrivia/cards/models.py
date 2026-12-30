from django.db import models


class RoundCard(models.Model):
    """One generated card: the ten words one team describes in one round of one match.

    Cards are game state, so they live in the database: they never expire or get
    culled while their match is still being played, and they are deleted with it.
    """

    match = models.ForeignKey("matches.Match", on_delete=models.CASCADE, related_name="cards")
    round_number = models.PositiveSmallIntegerField()
    position = models.PositiveSmallIntegerField()
    # Ten {"word", "alias", "hint"} entries, exactly as checked by cards.rules.check_card.
    words = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["match", "round_number", "position"], name="one_card_per_team_per_round"),
        ]

    def __str__(self):
        return f"Card {self.match_id} round {self.round_number} team {self.position}"
