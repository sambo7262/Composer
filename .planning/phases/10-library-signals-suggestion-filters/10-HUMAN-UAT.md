---
status: partial
phase: 10-library-signals-suggestion-filters
source: [10-VERIFICATION.md]
started: 2026-12-22T22:03:27Z
updated: 2026-12-22T22:03:27Z
---

## Current Test

[awaiting human testing — runs on the NAS after the combined Phase 10 + 11 deploy]

## Tests

### 1. Plex returns popularity and skip counts
expected: After the first post-deploy sync, the log line "Library signals after sync:" shows rating_count non-null > 0 (and skip_count non-null > 0 if Plex tracks skips); each artist's most-listened track has artist_popularity_rank = 1
result: [pending]

### 2. One-time queue cleanup
expected: On first boot, "Phase 10 song-dedupe migration complete" is logged; no rated song or duplicate copy remains in Composer · Suggestions
result: [pending]

### 3. Rating removes other copies
expected: Rating a track whose other copy is queued removes that copy from Composer · Suggestions within one event cycle
result: [pending]

### 4. Queue fills to 40 without stalling
expected: After plays, Composer · Suggestions refills to 40; "refill_mirror_sql filters:" log lines show picks=N/N; no "after second pass" warnings in normal use
result: [pending]

## Summary

total: 4
passed: 0
issues: 0
pending: 4
skipped: 0
blocked: 0

## Gaps
