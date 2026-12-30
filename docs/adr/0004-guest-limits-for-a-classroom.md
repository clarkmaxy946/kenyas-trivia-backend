# 0004 Guest limits sized for a classroom

**Context.** Anyone can start a guest session, and each guest's first match queues a model job.
One address may start 20 guests an hour (`THROTTLE_GUEST`), so 25 addresses could queue 25 live
jobs (review v4, issue 9).

**Decision.** Accept it for the classroom and the demo. Since v4, a match left idle in setup for a
minute is abandoned before the model is called, and the circuit breaker (0008) stops a flood from
hammering a failing service. For a demo where every phone shares one Wi-Fi address, raise
`THROTTLE_GUEST` and `THROTTLE_SIGNUP` (deploy/README.md).

**Why.** The game is played in rooms of friends. A lower limit would block a real class sharing
one public address before it would stop an attacker with many addresses.

**Revisit before any public launch:** add a cap on live jobs (queued or running) per address,
checked when a job is queued, with a test that one address cannot hold more than the cap.
