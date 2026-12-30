# 0006 A tiebreaker without cards ends in a draw, and says why

**Context.** The tiebreaker's cards are made only when round 2 ends level, so players wait a few
seconds for them. If they cannot be made, the match ended as a draw before `cards_failed` could be
shown, and the README claimed "on cards_failed, offer Try again" for every round (issue 19).

**Options.** (a) Keep it, and say why the match ended. (b) Make the tiebreaker's cards in the
background as round 2 starts, and cancel them if the scores are not level: no wait and no draw,
but model work for every match, most of it thrown away.

**Decision.** (a). A finished match's `result` has `reason`: `decided`, `draw` (still level after
the tiebreaker) or `tiebreaker_cards_failed` (level, and the tiebreaker could not be made). The
README says so, and `play.py` tells the players.

**Why.** Model calls are the scarce resource. A tie that stands because the cards failed is rare
(each card is tried three times, and the breaker only opens when the service is down) and
harmless, as long as the players are told.

**Pinned by** `test_tiebreaker_cards_that_fail_end_in_a_draw_and_say_why`.
