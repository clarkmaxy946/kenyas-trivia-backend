# 0002 Cards live in a table, not the cache

**Context.** Until v2 the generated cards sat in the cache, which could evict them mid-match.

**Decision.** One `RoundCard` row per card (`cards/models.py`), unique per match, round and team,
deleted with the match or when it ends. The cache only holds rate-limit counters and the worker's
circuit breaker, which may be lost without harm.

**Why.** Cards are game state. A row cannot be evicted, the database enforces one card per slot,
and the worker checks a new card against the match's other words under the match lock.

**Revisit** only if card reads ever show up near the top of `pg_stat_statements`.
