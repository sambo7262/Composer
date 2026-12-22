---
phase: 10-library-signals-suggestion-filters
verified: 2026-12-22T22:30:00Z
status: human_needed
score: 5/5 must-haves verified (code level)
human_verification:
  - test: "After deploy and first full sync, check the sync log line 'Library signals after sync' and inspect Track rows"
    expected: "rating_count / skip_count non-null where Plex has them; each artist's top rating_count track has artist_popularity_rank=1"
    why_human: "Needs the live Plex server to return ratingCount/skipCount in listings"
  - test: "Check Composer · Suggestions after the one-shot dedupe migration on first boot"
    expected: "No rated song (on any album) and no duplicate song in the queue, in mirror and Plex"
    why_human: "Needs live Plex playlist and real library data"
  - test: "Rate a queued track's duplicate copy in Plexamp"
    expected: "Other queued copy removed from mirror and Plex playlist within one event cycle"
    why_human: "Needs live Plex webhook and playlist"
  - test: "Play from Suggestions with a small deficit (1) and confirm the queue refills to 40, then check weekly prune and discovery"
    expected: "Queue holds 40; not stalled (review WR-01: unanalyzed unrated tracks could yield empty pools)"
    why_human: "Depends on how many unrated NAS tracks have audio features"
---

# Phase 10: Library Signals + Suggestion Filters Verification Report

**Phase Goal:** Composer knows each track's popularity within its artist and how often it's skipped, and the Suggestions queue never contains already-rated songs, duplicate copies, or skip-heavy tracks, at a target size of 40.
**Status:** human_needed (code-level verification passed; live-Plex behaviour is NAS-only)
**Re-verification:** No

## Observable Truths

| # | Truth | Status | Evidence |
|---|-------|--------|----------|
| 1 | Tracks carry popularity and skip counts; within-artist rank computed | VERIFIED (code) | `Track.rating_count`, `skip_count`, `artist_popularity_rank` in `app/models/track.py`. Columns are added in `app/database.py`. `plex_client._map_track` reads them via `_raw_int_attr`. `sync_service` upserts them on existing rows. `_recompute_artist_popularity_rank_sync` uses a `PARTITION BY` artist window ordered by `rating_count DESC`, and is called after sync. |
| 2 | Rated songs and duplicates never queued | VERIFIED | `song_key.py` normalizes artist and title. `refill_mirror_sql` filters `rated_keys` and passes `song_keys_taken` to `select_diverse_picks`. Weekly discovery filters rated and mirror keys. |
| 3 | Rating a track evicts other queued copies | VERIFIED (code) | `event_handlers.py:229-237` calls `remove_rated_song_from_queue`. The one-shot migration `run_phase_10_suggestions_song_dedupe` is gated by `MigrationLog` and is wired in `main.py`. |
| 4 | Skip-heavy unrated tracks excluded | VERIFIED | SQL has `skip_count IS NOT NULL AND >= SUGGESTIONS_SKIP_MIN(2) AND >= COALESCE(view_count,0)`. NULL never excludes. The same filter applies in discovery. |
| 5 | Target 40 across refill, prune and discovery | VERIFIED | `SUGGESTIONS_TARGET_SIZE = 40`. Refill, eviction cap and discovery all reference it. The discovery pick range was scaled to match. |

**Score:** 5/5

### Review fix check
- CR-01: the second pass now lazily fetches pools for vibes allocated zero picks (`suggestions_service.py` ~1405-1425), so a deficit-1 refill no longer stalls on an empty top vibe.
- WR-02: raw-XML reads avoid PlexAPI auto-reload. `_map_track` may still run on the event loop; this is advisory and unfixed.

### Probe Execution
No probes declared. Skipped.

### Behavioral Spot-Checks
| Behavior | Command | Result | Status |
|----------|---------|--------|--------|
| Phase 10 tests | `.venv/bin/python -m pytest tests/test_phase10_library_signals.py tests/test_phase10_suggestion_filters.py tests/test_phase10_rated_song_cleanup.py tests/test_song_key.py -q` | 68 passed | PASS |

### Requirements Coverage
| Requirement | Plan | Status |
|-------------|------|--------|
| SYNC-05, SYNC-06, SYNC-07 | 10-01 | SATISFIED (code) |
| SUGG-15, SUGG-16, SUGG-19, SUGG-20 | 10-02 | SATISFIED |
| SUGG-17, SUGG-18 | 10-03 | SATISFIED (code) |

All 9 IDs appear in plan frontmatter and in REQUIREMENTS.md, and none are orphaned. SUGG-22 is mapped to Phase 11, not here.

### Anti-Patterns / Open Advisory Items (non-blocking, from 10-REVIEW.md)
- WR-01 (warning): the rated-fallback was removed on purpose. If NAS unrated tracks lack audio features, every vibe pool is empty and the queue can drain. Check on the NAS.
- WR-03: the migration does not trigger a refill and calls Plex during startup. The queue stays short until the next play event.
- WR-04: weekly discovery does not re-check song filters at write time. This is a small race window.
- (Resolved in 9c4f91f: track mapping now runs inside asyncio.to_thread — plex_client.py:88, :110.)

## Gaps Summary
No code-level gaps. Every must-have is implemented, wired and covered by tests that pass. Remaining items need the live Plex server on the NAS (see human_verification), plus advisory WR-01/03/04 for the team to decide on.

_Verified: 2026-12-22_
_Verifier: Claude (gsd-verifier)_
