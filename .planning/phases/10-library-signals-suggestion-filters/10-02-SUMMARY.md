---
phase: 10-library-signals-suggestion-filters
plan: 02
subsystem: suggestions
tags: [suggestions, dedupe, song-key, skip-filter, discovery]
requires:
  - 10-01 (Track.skip_count / view_count)
provides:
  - app/services/song_key.py (song_key, read_rated_song_keys_sync, read_mirror_song_keys_sync)
  - SUGGESTIONS_TARGET_SIZE = 40, SUGGESTIONS_SKIP_MIN = 2
  - suggestions_service._count_skip_excluded_tracks_sync
  - select_diverse_picks(song_keys_taken=...)
affects:
  - Phase 11 (share-based mix builds on refill_mirror_sql; rediscovery share replaces the removed rated fallback)
  - 10-03 (rating hook / one-shot dedupe can reuse song_key)
tech-stack:
  added: []
  patterns:
    - Shared song identity module with no service imports (cycle-free)
    - Python-side casefold filtering of SQL candidate pools (D-07)
    - Bounded single second pass over cached per-vibe pools
key-files:
  created:
    - app/services/song_key.py
    - tests/test_song_key.py
    - tests/test_phase10_suggestion_filters.py
  modified:
    - app/services/vibe_service.py
    - app/services/suggestions_service.py
    - app/services/suggestions_discovery.py
    - tests/test_suggestions_service.py
    - tests/test_suggestions_discovery.py
    - tests/test_event_handlers.py
decisions:
  - "Song key lives in new module app/services/song_key.py (imports only app.database), so every service can import it without circular-import risk"
  - "260517-vyq rated-TrackVibe refill fallback removed: under SUGG-15 every entry of that pool would be filtered; empty-vibe shares are filled by a bounded second pass instead"
  - "Skip-filter observability uses a library-wide COUNT of unrated skip-heavy tracks, because the filter itself stays SQL-side (D-12)"
metrics:
  duration: ~25min
  completed: 2026-12-22
  tasks: 3
  files: 9
---

# Phase 10 Plan 02: Suggestion Filters Summary

Both Suggestions candidate paths (the SQL refill and the weekly LLM discovery pool) now drop three kinds of track:
- songs already rated on any album
- songs already in the queue, and duplicate copies of one song
- skip-heavy unrated tracks

Both paths use one shared `song_key()` that vibe playlists also use. The queue target is raised to 40.

## Tasks

| Task | Name | Commit |
|------|------|--------|
| 1 | Shared song-key module + vibe_service reuse (D-06, D-07) | 977aa4a |
| 2 | Refill filters: rated-song, song dedupe, skip filter, target 40 | a9983a7 |
| 3 | Discovery pool filters + picks range (4, 9) | e17b93e |

## What was built

- **`app/services/song_key.py`:**
  - `song_key(artist, title)` normalizes both fields with `strip().casefold()`.
  - `read_rated_song_keys_sync()` returns the keys of songs with `user_rating > 0`.
  - `read_mirror_song_keys_sync()` returns the keys of songs in the queue.
  - `vibe_service._canonical_rating_keys_sync` now uses `song_key`, so vibes and Suggestions agree on what counts as the same song.
- **Refill (`suggestions_service`):**
  - **Constants:** `SUGGESTIONS_TARGET_SIZE = 40` and `SUGGESTIONS_SKIP_MIN = 2`.
  - **Skip filter:** an SQL skip clause with a bound `:skip_min` parameter in `_read_top_n_unrated_for_vibe_sync`.
  - **Loaded once per refill:** the rated keys and the queue keys.
  - **Rated-song filter:** pools drop rated songs in Python.
  - **Dedupe:** `select_diverse_picks(song_keys_taken=...)` tracks song keys across all vibes in one refill, so no song is picked twice.
  - **Rated fallback removed:** the 260517-vyq fallback to the rated vibe pool is gone. Instead, exactly one second pass over the cached `filtered_pools` (heaviest vibe first) fills any vibe's share that came up short. If picks are still short after that pass, a WARNING is logged.
  - **Logging:** one INFO line per refill: `rated-song excluded=… skip excluded=… picks=…/…`.
- **Discovery (`suggestions_discovery`):**
  - **Skip filter:** the same SQL skip clause.
  - **Song filters:** rated, in-queue and in-pool duplicate songs are dropped in Python before `_artist_spread_sample`.
  - **Logging:** one INFO line per call with the scanned, rated-song, mirror/dup, skip and kept counts.
  - **Pick count:** `WEEKLY_DISCOVERY_PICKS_RANGE = (4, 9)`, and `compute_adaptive_pick_count` now returns 4, 7 or 9.
  - **Target constant:** every consumer of the queue target reads `SUGGESTIONS_TARGET_SIZE`. No app code uses 30 as a literal target.

## Verification

- **New tests pass:** `tests/test_song_key.py` (7) and `tests/test_phase10_suggestion_filters.py` (27).
- **Red phase confirmed:** the Task 2 tests failed (14 of 15) when run against the pre-change code.
- **Full suite:** 14 failed / 1025 passed. The 14 failures are the same as the main baseline, so there are no new failures.

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 1 - Bug] tests/test_event_handlers.py hard-coded target 30**
- **Found during:** Task 2
- **Issue:** `test_no_op_when_track_not_in_mirror_revised` filled 30 queue rows to model "at target". Once the target became 40, it failed.
- **Fix:** the test now fills `SUGGESTIONS_TARGET_SIZE` rows. This file was not in the plan's `files_modified` list.
- **Commit:** a9983a7

**2. [Test update] Discovery prompt test expected "exactly 5" picks**
- **Issue:** under the new pick-count mapping, 15 plays gives 7 picks, not 5.
- **Fix:** the assertion now expects "exactly 7".
- **Commit:** e17b93e

### TDD gate note
For each task, the tests and the implementation went into one `feat` commit; there was no separate `test(...)` RED commit. For Task 2, RED was checked by running the new tests against the pre-change code (14 of 15 failed).

## Notes for NAS UAT

- After deploy, look for `refill_mirror_sql filters:` and `discovery eligible pool:` in the logs.
- If `skip excluded=0` everywhere, check 10-01's `Library signals after sync:` line to see whether `skip_count` is populated.
- `only N/40 picks after second pass` means the unrated candidate pools ran out.

## Threat Flags

None. The skip threshold is passed as a bound parameter, and the new log lines contain integer counts only.

## Self-Check: PASSED
- Files exist: app/services/song_key.py, tests/test_song_key.py, tests/test_phase10_suggestion_filters.py
- Commits exist: 977aa4a, a9983a7, e17b93e
