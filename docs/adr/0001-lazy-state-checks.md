# 0001 Lazy state checks on each call, not a scheduler

**Context.** A match changes with time: a turn runs out, setup is left idle, a card job passes its
deadline. Something has to notice.

**Decision.** Nothing runs on a timer. Every call on a match runs the checks first
(`matches/services.py`, `_refresh`), under the match's row lock. A status poll first asks
`MatchState.needs_refresh()` (`matches/state.py`), the read-only twin of `_refresh`; only if
something is due does it take the lock. The worker applies the one rule it needs (an idle setup is
abandoned) through `lock_match_for_cards`, the same function the matches app uses, so the setup
timeout has one owner.

**Why.** No scheduler process to deploy or keep alive, and every check runs in the same transaction
as the change it guards. The phone polls anyway, so a due change is seen within one poll interval.

**Revisit** if a match must change while nobody is calling it (for example to notify a second
phone). Then add a periodic task in the worker; the rules stay where they are.
