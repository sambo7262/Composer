---
phase: 11-share-based-queue-mix
plan: 01
subsystem: suggestions
tags: [suggestions, queue-mix, migration, sql, allocator]
requires:
  - Phase 10 Track.artist_popularity_rank / skip_count / added_at / last_viewed_at
  - Phase 10 skip rule (SUGGESTIONS_SKIP_MIN)
provides:
  - SuggestionsMirror.source column + idempotent migration
  - Source tagging at both mirror write sites (sql refill, weekly discovery)
  - share_targets / normalize_source / allocate_share_slots (pure)
  - _read_mirror_source_counts_sync
  - _read_popular_unrated_pool_sync / _read_rediscovery_pool_sync / _read_new_arrival_pool_sync
affects:
  - app/services/suggestions_service.py::refill_mirror_sql (wired in 11-02)
  - /debug/suggestions queue mix (11-03)
tech-stack:
  added: []
  patterns:
    - Shared module-level SQL exclusion fragments (_SHARE_POOL_EXCLUSIONS_SQL, _SKIP_HEAVY_EXCLUSION_SQL) concatenated into pool queries; all values bound
key-files:
  created:
    - tests/test_phase11_share_pools.py
  modified:
    - app/models/suggestions.py
    - app/database.py
    - app/services/suggestions_service.py
    - app/services/suggestions_discovery.py
decisions:
  - "Phase 11: mirror source NULL/discovery/unknown normalize to vibe_fit; specials are popular/rediscovery/new_arrival"
  - "Phase 11: share pool readers return vibe_id=None, distance=None and their own rationale; SQL refill writer honors pick rationale and binds score NULL"
  - "Phase 11: pool exclusions live in one SQL fragment; _read_top_n_unrated_for_vibe_sync SQL left untouched"
metrics:
  duration: ~20min
  completed: 2026-12-22
  tasks: 2
  files: 5
---

# Phase 11 Plan 01: Share Mix Foundation Summary

Every queued pick can now carry a source tag (`suggestionsmirror.source`, migrated idempotently on legacy DBs). The plan also adds a pure D-04 allocator over 24/8/4/4 share targets and three SQL pool readers (popular-unrated by within-artist rank, rediscovery of rated tracks unplayed 180+ days, new arrivals from the last 30 days). Refill behavior does not change yet; 11-02 wires these in.

## What Was Built

**Task 1 — source column + tagging (c5f741a)**
- `SuggestionsMirror.source: Optional[str]`. The allowed values are documented in the model docstring.
- `_migrate_add_columns` runs `ALTER TABLE suggestionsmirror ADD COLUMN source TEXT` (no DEFAULT) when the table exists and has no `source` column, and logs "Phase 11 migration: added suggestionsmirror.source column".
- `_write_sql_refill_results_sync` writes `source` (`pick.get("source") or "vibe_fit"`) and uses `.get()` for vibe_id and distance. It keeps the pick's own rationale when present. Otherwise it writes "Closest match for {vname} (distance …)", leaving out the distance when it is None.
- `_read_top_n_unrated_for_vibe_sync` dicts now include `"source": "vibe_fit"`.
- The weekly discovery INSERT writes the literal `'discovery'`.

**Task 2 — allocator + pools (e200c69)**
- Constants added: `SUGGESTIONS_SHARE_POPULAR/REDISCOVERY/NEW_ARRIVAL`, `SUGGESTIONS_POPULAR_MAX_RANK=3`, `SUGGESTIONS_REDISCOVERY_MIN_DAYS=180`, `SUGGESTIONS_REDISCOVERY_SAMPLE=100`, `SUGGESTIONS_NEW_ARRIVAL_DAYS=30`, `SUGGESTIONS_SHARE_POOL_LIMIT=400`, `SHARE_SOURCES`, `SPECIAL_SHARE_PRIORITY`.
- `normalize_source`, `share_targets`, `allocate_share_slots`: the allocator handles largest want first, breaks ties as popular > new_arrival > rediscovery, never gives a share more than its want, sends the remainder to vibe_fit, and always returns a total of max(0, deficit).
- `_read_mirror_source_counts_sync`: a single GROUP BY query folded through `normalize_source`.
- Three `_read_*_pool_sync` readers. None of them require audio features. Popular orders by `artist_popularity_rank ASC, RANDOM()` and never by rating_count. Rediscovery orders NULL last-played values last and does not apply the skip clause. New arrival orders by `added_at DESC`.

## Verification

- `tests/test_phase11_share_pools.py`: 29 tests pass (migration, write sites, allocator examples and invariants, mirror counts, all pool filters and ordering).
- `tests/test_suggestions_service.py` passes, including the AST shape test.
- Full suite: 14 failed / 1075 passed. All 14 failures are the known baseline set (audio_analyzer, chat_service, sync_*, REQUIREMENTS SUGG-12 doc test). There are no new failures.
- Acceptance greps: the 7 new defs are present, the 5 constants are present, and no ORDER BY uses rating_count.

## Deviations from Plan

**1. [Rule 3 - Blocking] Migration test seeds the full schema first.** `_migrate_add_columns` alters `track` before it reaches the Phase 11 block, so a database that only has the legacy mirror table raised `no such table: track`. The test now uses the `db` fixture (create_all) and then replaces `suggestionsmirror` with the pre-Phase 11 schema. Only the test changed; production code is unaffected.

**2. TDD ordering.** Tests and implementation were committed together in one `feat` commit per task. No separate `test(...)` RED commits were made. Behavior coverage matches the plan's `<behavior>` lists.

## TDD Gate Compliance

Warning: no standalone RED (`test(...)`) commits exist for either task. Tests were written alongside the implementation and are included in the feat commits.

## Known Stubs

None. The pool readers and allocator are intentionally not yet called from `refill_mirror_sql`; Plan 11-02 owns that wiring.

## Self-Check: PASSED

- FOUND: tests/test_phase11_share_pools.py, app/models/suggestions.py, app/database.py, app/services/suggestions_service.py, app/services/suggestions_discovery.py
- FOUND commits: c5f741a, e200c69
