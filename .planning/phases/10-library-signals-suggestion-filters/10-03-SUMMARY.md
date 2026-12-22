---
phase: 10-library-signals-suggestion-filters
plan: 03
subsystem: suggestions
tags: [suggestions, dedupe, song-key, rating-hook, migration]
requires:
  - 10-02 (app/services/song_key.py)
provides:
  - suggestions_service.remove_rated_song_from_queue
  - suggestions_service.run_phase_10_suggestions_song_dedupe
  - PHASE_10_SONG_DEDUPE_MIGRATION_ID = "10-suggestions-song-dedupe"
  - suggestions_service._push_removals_to_suggestions_plex (best-effort, never raises)
affects:
  - Phase 11 (rediscovery share must not be undone by the rating hook — it only evicts on a NEW rating event)
tech-stack:
  added: []
  patterns:
    - MigrationLog-gated lifespan one-shot (mirrors 8.3 trim)
    - Best-effort Plex push helper that cannot raise, so callers need no inner try
key-files:
  created:
    - tests/test_phase10_rated_song_cleanup.py
  modified:
    - app/services/suggestions_service.py
    - app/services/event_handlers.py
    - app/main.py
decisions:
  - "Plex-removal logic factored into _push_removals_to_suggestions_plex (never raises), shared by the rating hook and the migration"
  - "Rating hook refills only when it removed something (deficit gate would no-op otherwise)"
  - "Migration does not refill; the next play / weekly tick refills via the deficit gate"
metrics:
  duration: ~15min
  completed: 2026-12-22
  tasks: 2
  files: 4
---

# Phase 10 Plan 03: Rated-Song Queue Cleanup Summary

Rating a track now removes every queued copy of that song from SuggestionsMirror and from the Composer · Suggestions Plex playlist, on any album and including the rated track itself, and then refills the queue. On the first boot after deploy, a one-shot MigrationLog-gated job removes two kinds of row already in the queue: songs that are rated anywhere, and duplicate copies of a song (the oldest copy is kept).

## Tasks

| Task | Name | Commit |
|------|------|--------|
| 1 | suggestions_service rated-song removal + one-shot song dedupe migration (SUGG-17, SUGG-18) | a0e0f03 |
| 2 | Wire rating hook + lifespan migration (SUGG-17, SUGG-18) | 7292322 |

## What was built

- **`suggestions_service`:**
  - **Sync helpers:**
    - `_read_song_key_for_rating_key_sync`
    - `_delete_mirror_rows_for_song_sync`
    - `_delete_mirror_song_violations_sync`, which walks queue rows oldest-first by `(added_at, id)`: a rated song is removed, a song already seen is removed, otherwise the song is marked seen.
    - Small session-scoped helpers `_read_mirror_rows_with_song_sync` and `_delete_mirror_ids_sync`.
    - Song matching runs in Python with `song_key` (D-07). Every delete uses bound parameters.
  - **`_push_removals_to_suggestions_plex(keys, context)`:**
    - Skips Plex when there is no Suggestions playlist yet, or when it is still the deferred `""` sentinel.
    - Calls `remove_tracks_from_suggestions_playlist` through the module-global name, which keeps the OPS-06 `is_managed_playlist` guard.
    - Handles errors with the same NotFound handling as the 8.3 trim and never raises. Logs contain counts only, never the token.
  - **`remove_rated_song_from_queue(rk)`:** looks up the song key, deletes the matching queue rows, pushes the removals to Plex, then calls `maybe_schedule_refill()`. Returns the number of rows removed.
  - **`run_phase_10_suggestions_song_dedupe()`:** uses the same gate as the 8.3 trim:
    - It sets an in-progress marker before starting.
    - A DB failure leaves `completed_at` NULL, so the next boot retries.
    - A Plex failure still stamps the migration complete.
- **`event_handlers.handle_rating_changed`:** a new best-effort hook runs after artist recovery. When `new_rating > 0`, it lazily imports `suggestions_service` and calls `remove_rated_song_from_queue`. The file still makes no PlexAPI calls, so the AST test passes.
- **`app/main.py` lifespan:** `await run_phase_10_suggestions_song_dedupe()` runs after the 8.3 trim and before `get_event_bus()`.

## Verification

- **New tests:** `tests/test_phase10_rated_song_cleanup.py`, 20 tests, all passing. They cover:
  - sibling removal
  - removal of the rated track itself
  - case- and whitespace-insensitive matching
  - no-match and empty-key handling
  - Plex errors (generic, 404 string, plexapi NotFound)
  - a missing or deferred playlist
  - the migration's removal set and stamp
  - the second-run no-op
  - a Plex failure still stamping, and a DB failure leaving the gate open
  - the hook call, and no call when the rating is 0 or None
  - a failing hook not blocking the rating update
  - lifespan ordering
- **Neighbouring test files:** `tests/test_suggestions_service.py` (including `TestSuggestionsServiceAstShape`), `tests/test_event_handlers.py` (including `test_no_blocking_plexapi_in_async`) and `tests/test_event_handlers_phase6.py` all pass.
- **Full suite:** 14 failed / 1045 passed. The 14 failures are the same as the main baseline, so there are no new failures.
- **Acceptance greps:** each greps to exactly 1.

## Deviations from Plan

**Small factoring beyond the plan:** two session-taking helpers, `_read_mirror_rows_with_song_sync(session)` and `_delete_mirror_ids_sync(session, ids)`, are shared by both delete paths. Both names end in `_sync`, so the AST shape test still passes. Otherwise the plan was executed as written.

### TDD gate note
Each task's tests and implementation went into one `feat` commit, with no separate `test(...)` RED commit. That is the same pattern as 10-02.

## Notes for NAS UAT

- **First boot:** look for `Phase 10 song-dedupe migration complete: removed N rated-song rows, M duplicate copies`.
- **On a 5-star rate of a queued song or one of its copies:** look for `Rated rk=…: removed N queued copies of the song from Suggestions`.
- **Not pushed:** Phase 10 ships together with Phase 11.

## Threat Flags

None. T-10-08 through T-10-11 are handled as planned:
- bound SQL parameters
- the managed-playlist guard on the existing remover
- no token in logs
- every new path is best-effort

## Self-Check: PASSED
- Files exist: tests/test_phase10_rated_song_cleanup.py, app/services/suggestions_service.py, app/services/event_handlers.py, app/main.py
- Commits exist: a0e0f03, 7292322
