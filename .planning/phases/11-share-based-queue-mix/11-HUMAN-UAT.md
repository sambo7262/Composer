---
status: partial
phase: 11-share-based-queue-mix
source: [11-VERIFICATION.md]
started: 2026-12-22T23:26:17Z
updated: 2026-12-23T23:20:00Z
---

## Current Test

[NAS deploy a58d070 checked via logs 2026-12-23; remaining items deferred at v2.1 close]

## Tests

### 1. First refill after deploy
expected: The 30→40 gap fills mostly from special shares; "refill shares:" log line shows popular/new_arrival picks; /debug/suggestions shows Queue mix with legacy rows as "vibe_fit (legacy)"
result: passed — "refill shares: vibe_fit=4/4 popular=0/8 rediscovery=4/0 new_arrival=4/4 overflow=4" (popular 0 because refill ran before sync populated ranks; carry/overflow worked, 12/12 picks)

### 2. Mix converges toward 24/8/4/4
expected: Over several days of plays, /debug/suggestions Queue mix trends to vibe_fit 24 · popular 8 · rediscovery ≤4 · new_arrival 4 (new_arrival lower if <4 tracks added in last 30 days — slots go to other shares, queue still 40)
result: pending (deferred at v2.1 close — needs days of plays)

### 3. Popular picks are each artist's best-known songs
expected: Popular-share tracks in the queue are recognizable hits of many different artists, not dominated by a few big ones
result: pending (deferred at v2.1 close — popular fills over next ~8 plays now that ranks exist)

### 4. Rediscovered favorites are genuinely old
expected: Rediscovery-share tracks are 5★ tracks you haven't played in 6+ months (not something played recently); they stay in the queue until played or expired
result: pending (deferred at v2.1 close — rediscovery picks landed; age not yet eyeballed)

## Summary

total: 4
passed: 1
issues: 0
pending: 3
skipped: 0
blocked: 0

## Gaps
