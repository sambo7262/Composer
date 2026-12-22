---
status: partial
phase: 11-share-based-queue-mix
source: [11-VERIFICATION.md]
started: 2026-12-22T23:26:17Z
updated: 2026-12-22T23:26:17Z
---

## Current Test

[awaiting human testing — runs on the NAS after the combined Phase 10 + 11 deploy]

## Tests

### 1. First refill after deploy
expected: The 30→40 gap fills mostly from special shares; "refill shares:" log line shows popular/new_arrival picks; /debug/suggestions shows Queue mix with legacy rows as "vibe_fit (legacy)"
result: [pending]

### 2. Mix converges toward 24/8/4/4
expected: Over several days of plays, /debug/suggestions Queue mix trends to vibe_fit 24 · popular 8 · rediscovery ≤4 · new_arrival 4 (new_arrival lower if <4 tracks added in last 30 days — slots go to other shares, queue still 40)
result: [pending]

### 3. Popular picks are each artist's best-known songs
expected: Popular-share tracks in the queue are recognizable hits of many different artists, not dominated by a few big ones
result: [pending]

### 4. Rediscovered favorites are genuinely old
expected: Rediscovery-share tracks are 5★ tracks you haven't played in 6+ months (not something played recently); they stay in the queue until played or expired
result: [pending]

## Summary

total: 4
passed: 0
issues: 0
pending: 4
skipped: 0
blocked: 0

## Gaps
