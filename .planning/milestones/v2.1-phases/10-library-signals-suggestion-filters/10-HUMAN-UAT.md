---
status: partial
phase: 10-library-signals-suggestion-filters
source: [10-VERIFICATION.md]
started: 2026-12-22T22:03:27Z
updated: 2026-12-23T23:20:00Z
---

## Current Test

[NAS deploy a58d070 checked via logs 2026-12-23; remaining items deferred at v2.1 close]

## Tests

### 1. Plex returns popularity and skip counts
expected: After the first post-deploy sync, the log line "Library signals after sync:" shows rating_count non-null > 0 (and skip_count non-null > 0 if Plex tracks skips); each artist's most-listened track has artist_popularity_rank = 1
result: passed — "Library signals after sync: rating_count non-null=12006 skip_count non-null=980 ranked=12006 / total=13270"

### 2. One-time queue cleanup
expected: On first boot, "Phase 10 song-dedupe migration complete" is logged; no rated song or duplicate copy remains in Composer · Suggestions
result: passed — "Phase 10 song-dedupe migration complete: removed 2 rated-song rows, 0 duplicate copies"

### 3. Rating removes other copies
expected: Rating a track whose other copy is queued removes that copy from Composer · Suggestions within one event cycle
result: pending (deferred at v2.1 close — not exercised yet)

### 4. Queue fills to 40 without stalling
expected: After plays, Composer · Suggestions refills to 40; "refill_mirror_sql filters:" log lines show picks=N/N; no "after second pass" warnings in normal use
result: passed — first refill picks=12/12; weekly prune final_plex_count=40 = mirror_size

## Summary

total: 4
passed: 3
issues: 0
pending: 1
skipped: 0
blocked: 0

## Gaps
