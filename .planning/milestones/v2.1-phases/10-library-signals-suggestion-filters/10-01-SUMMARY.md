---
phase: 10-library-signals-suggestion-filters
plan: 01
subsystem: sync
tags: [plex, sync, sqlite, window-function, library-signals]
requires: []
provides:
  - Track.rating_count / Track.skip_count / Track.artist_popularity_rank
  - sync_service._recompute_artist_popularity_rank_sync
affects:
  - 10-02 (skip filter reads skip_count + view_count)
  - Phase 11 (popular-unrated share reads artist_popularity_rank)
tech-stack:
  added: []
  patterns:
    - SQLite user-defined deterministic function (composer_artist_key) for casefold partitioning
    - Window SELECT + executemany UPDATE (no correlated subquery)
key-files:
  created:
    - tests/test_phase10_library_signals.py
  modified:
    - app/models/track.py
    - app/database.py
    - app/services/plex_client.py
    - app/services/sync_service.py
decisions:
  - "Rank recompute lives in sync_service (no new module); artist key inlined as strip().casefold() mirroring suggestions_service._artist_key"
  - "view_count is refreshed on existing rows alongside skip_count so the D-12 skip filter compares one Plex snapshot; user_rating is NOT refreshed by sync (owned by event/rating path)"
metrics:
  duration: ~20min
  completed: 2026-12-22
  tasks: 2
  files: 5
---

# Phase 10 Plan 01: Library Signals Summary

Each Track now stores Plex `ratingCount` (Last.fm listener count) and `skipCount`. Every full sync refreshes both on existing rows as well as new ones. After each sync, an `artist_popularity_rank` is computed within each artist: one `ROW_NUMBER()` window pass, partitioned on a casefold/strip artist key, written back with a single `executemany`. A log line then reports how many tracks carry each signal.

## Tasks

| Task | Name | Commits |
|------|------|---------|
| 1 | Track columns, migration, Plex mapping, upsert refresh (SYNC-05/06) | 1eb8a1e (RED), 7ab11ca (GREEN) |
| 2 | Within-artist popularity rank + post-sync signal log (SYNC-07) | 751ed2f (RED), 76fc745 (GREEN) |

## What was built

- **Model:** `Track.rating_count`, `Track.skip_count`, `Track.artist_popularity_rank` (all `Optional[int]`, default NULL, no indexes).
- **Migration:** `_migrate_add_columns` adds the three `INTEGER` columns without a DEFAULT, because NULL means "no signal" (D-05). Tested on a minimal legacy track table: the existing row is preserved and running the migration twice is safe.
- **Mapping:** `_map_track` emits `rating_count` and `skip_count` via defensive `getattr(..., None)`.
- **Upsert (SYNC-06):** the existing-row branch refreshes `rating_count`, `skip_count` and `view_count` using the optional-key idiom, so legacy dict shapes never overwrite stored values. The new-row branch sets all three.
- **Rank (SYNC-07):** `_recompute_artist_popularity_rank_sync()`:
  - Registers `composer_artist_key` as a deterministic SQLite function on the raw DBAPI connection.
  - Runs one window SELECT ordered by `rating_count DESC, id ASC`, then a single `executemany` UPDATE.
  - Resets stale ranks to NULL where `rating_count IS NULL`.
  - Returns `{rating_count_nonnull, skip_count_nonnull, ranked, total}`.
- **run_sync:** after `_update_sync_state_sync`, a try/except block calls the recompute through `asyncio.to_thread` and logs `Library signals after sync: rating_count non-null=… skip_count non-null=… ranked=… / total=…`. If it fails, the error is logged and the sync continues: the state stays COMPLETED and the analysis trigger still fires (covered by a resilience test).

## Verification

- `tests/test_phase10_library_signals.py`: 13 tests pass. They cover mapping, upsert (new, existing and legacy shape), migration, per-artist ranks, Björk/" BJÖRK " normalization, NULL and stale-rank reset, tie-break by id, returned counts, a 3000-track/150-artist check against a reference ranking (well under 5s), and run_sync resilience.
- Target modules (`test_sync_service`, `test_plex_client_tracks`, `test_database`): only the 2 known baseline failures (`test_delta_sync_when_last_sync_exists`, `test_fallback_to_full_sync_when_delta_returns_zero`).
- Full suite: 14 failed / 991 passed, the same 14 failures as the main baseline. No new failures.

## Deviations from Plan

None. The plan was executed as written. One small addition: the returned stats dict includes a `total` key so the log line can print `/ total=%d`.

## Notes for NAS UAT

- After the first post-deploy sync, look for `Library signals after sync:` in the logs. If `rating_count non-null=0`, Plex is not returning `ratingCount` in `searchTracks` listings. Per D-05, the filters then treat everything as "no signal" and exclude nothing.

## Threat Flags

None. Plex values are stored only through ORM or bound parameters, and the log line contains integer counts only.

## Self-Check: PASSED
- Files exist: tests/test_phase10_library_signals.py, app/models/track.py, app/database.py, app/services/plex_client.py, app/services/sync_service.py
- Commits exist: 1eb8a1e, 7ab11ca, 751ed2f, 76fc745
