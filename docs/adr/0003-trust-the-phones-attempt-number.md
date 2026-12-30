# 0003 The server trusts the phone's attempt number

**Context.** A turn lasts 55 seconds. A submission is accepted up to 10 seconds late, or up to
2 minutes if the phone says it is a retry (`attempt` 2 or more), because a phone on a bad network
may need several tries (`matches/timing.py`). The server cannot tell a lost request from a phone
that claims a retry it never made: a first submission at 110 s that says "attempt 2" scores
(review v4, issue 8).

**Decision.** Keep trusting the phone for the retry window. The early-finish bonus does not trust
it: the server's own clock must agree (55 s plus 3 s).

**Why.** Both teams play on one phone, in one room. Cheating the retry window only cheats your
friends, and there is no ranking between groups to protect. Counting attempts on the server would
need every try to reach it, which is exactly what fails on a bad network.

**Pinned by** `matches/test_services.py`,
`test_decision_0003_the_phones_attempt_number_is_trusted`, so changing it has to be deliberate.

**Revisit** the day scores are compared between groups (a leaderboard, a tournament): then the
server records each attempt itself and the retry window starts from the first one it saw.
