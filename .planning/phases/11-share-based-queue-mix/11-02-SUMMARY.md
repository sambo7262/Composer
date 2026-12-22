---
phase: 11-share-based-queue-mix
plan: 02
subsystem: suggestions
tags: [suggestions, queue-mix, refill, overflow, rediscovery]
requires:
  - 11-01 allocate_share_slots / _read_mirror_source_counts_sync / share pool readers / source column
  - Phase 10 two-pass vibe-fit refill (CR-01 lazy fetch), rated-song filter, song dedupe
provides:
  - Share-aware refill_mirror_sql (24/8/4/4 against current composition, overflow to vibe-fit, shuffle, per-share log)
  - _pick_vibe_fit async helper (Phase 10 two-pass, target-parameterized)
  - Rediscovery-protected rated-song eviction (rating hook + Phase 10 one-shot dedupe)
affects:
  - app/services/suggestions_service.py::refill_mirror_sql
  - app/services/suggestions_service.py::_read_mirror_rows_with_song_sync
  - /debug/suggestions queue mix (11-03 reads the source column)
tech-stack:
  added: []
  patterns:
    - One shared variety state (artist_counts, cooldown, rated_keys, song_keys_taken, chosen_ids) across every share in a refill
    - Special-share shortfall -> overflow added to vibe_fit target (no-stall)
key-files:
  created:
    - tests/test_phase11_share_refill.py
  modified:
    - app/services/suggestions_service.py
    - tests/test_phase10_suggestion_filters.py
decisions:
  - "Phase 11: refill picks special shares (popular, new_arrival, rediscovery) before vibe-fit; vibe_target = vibe_fit allocation + overflow"
  - "Phase 11: special pools are fetched only when their allocation > 0 (deficit-1 vibe-fit refill stays at the Phase 10 cost)"
  - "Phase 11: RefillResult.shortlist_size is now the deficit"
  - "Phase 11 D-10: rediscovery rows are excluded at _read_mirror_rows_with_song_sync; NULL-source legacy rows are still evicted"
metrics:
  duration: ~25min
  completed: 2026-12-22
  tasks: 2
  files: 3
---

# Phase 11 Plan 02: Share-Aware Refill Summary

`refill_mirror_sql` now builds the Suggestions queue from 24 vibe-fit / 8 popular / 4 rediscovery / 4 new-arrival shares, measured against the queue's current composition. Any special-share shortfall overflows into Phase 10's two-pass vibe-fit picker, so the queue still reaches 40 when every special pool is empty. Each batch is shuffled before it is written, and each refill logs one `refill shares:` line. Rediscovery rows can no longer be evicted by the rated-song cleanup paths.

## What Was Built

**Task 1 — share-aware refill (48ef0f5)**
- After the active-vibes check, the refill reads `_read_mirror_source_counts_sync` and calls `allocate_share_slots(deficit, current_counts, target)`.
- The variety state is loaded once and shared by every share: artist counts and cooldown, rated song keys, mirror song keys, and chosen ids.
- Special shares are picked in `SPECIAL_SHARE_PRIORITY` order, and only when their allocation is above 0. Popular and new_arrival apply the rated-song filter; rediscovery does not (D-07). Every share goes through `select_diverse_picks` with the shared state. `overflow += alloc - len(chosen)`.
- The vibe-fit logic moved into `async _pick_vibe_fit(vibe_target, ...)`: largest-remainder allocation across vibes, a first pass, and a bounded second pass that still lazily fetches unallocated vibes (CR-01). It is skipped when `vibe_target == 0`.
- The existing "after second pass" WARNING (now total picks vs deficit) and the "filters:" INFO line are kept. A new INFO line has the form `refill shares: vibe_fit=a/A popular=a/A rediscovery=a/A new_arrival=a/A overflow=N`.
- `random.shuffle(picks)` (module-level `import random`) runs before `_write_sql_refill_results_sync`. `shortlist_size` is now the deficit.

**Task 2 — D-10 rediscovery protection (1a8fa14)**
- `_read_mirror_rows_with_song_sync` now has `WHERE COALESCE(sm.source, '') != 'rediscovery'`, a static literal with no interpolation (T-11-05). The rating hook (`_delete_mirror_rows_for_song_sync`) and the one-shot dedupe (`_delete_mirror_song_violations_sync`) both use this reader, so both get the guard. `event_handlers.py` is unchanged.
- Drain audit: none of the following filter mirror rows by `user_rating`, so none need a change: drain-on-play (`_delete_mirror_row_sync`), the 8.3 trim (`_evict_oldest_mirror_rows_sync`), expire-by-age (`_expire_stale_mirror_rows_sync`) and the weekly Plex prune (it reads mirror keys only). `_soft_negative_sweep_sync` only writes soft NegativeSignals for unrated tracks and does not touch the mirror.

## Verification

- `tests/test_phase11_share_refill.py`: 19 tests, all with live pools (no stubs). Together with `test_phase11_share_pools.py`, 48 tests pass. Coverage:
  - Critical no-stall check: 40 vibe_fit rows, `overflow=16`.
  - Exact 24/8/4/4 mix, with a rating check per source.
  - Rediscovery ceiling of 4 with 200 candidates.
  - Deficit-1 refills for popular, vibe_fit and overflow, plus a deficit-1 overflow where the heaviest vibe has a NULL centroid.
  - Legacy NULL-source rows count as vibe_fit, so the deficit goes to popular.
  - Rated-song filter on specials, with the rediscovery pick kept.
  - Song dedupe across popular and new_arrival.
  - Rediscovery dedupe against the mirror (overflows to vibe_fit).
  - Skip filter on live special shares.
  - Per-artist cap across shares.
  - Shuffle via a spy on `random.shuffle`.
  - No LLM is called.
  - D-10: the rating hook keeps rediscovery rows, still evicts vibe_fit siblings and still evicts NULL-source rows; the one-shot dedupe skips rediscovery rows.
- Full suite: **14 failed / 1094 passed**. The 14 failures are exactly the known baseline set: audio_analyzer x3, chat_service x4, the suggestions_discovery REQUIREMENTS doc test, sync_api x1, sync_scheduler x3 and sync_service x2. There are no new failures.
- Acceptance greps: `refill shares: vibe_fit=` = 1, `allocate_share_slots(` = 2, `random.shuffle(picks)` = 1, `!= 'rediscovery'` = 1, autouse `no_special_share_pools` = 0, and `event_handlers.py` is unchanged.

## Stubbed Legacy Tests (`no_special_share_pools`, per-test only)

- `tests/test_phase10_suggestion_filters.py::TestRefillSecondPass::test_empty_vibe_share_filled_from_other_vibe`: its rated anchor/member tracks have NULL `last_viewed_at`, so they are now legitimately picked as rediscovery (rated ids appeared outside `b_ids`).
- `tests/test_phase10_suggestion_filters.py::TestRefillSecondPass::test_warns_when_pools_exhausted`: its rated anchor is now a legitimate rediscovery pick (4 picks instead of 3).

`test_rated_only_library_yields_zero_picks` still passes unstubbed, because at target=3 rediscovery rounds to 0 slots. It received only the docstring note. No assertions were changed. Neither `test_suggestions_service.py` nor `test_phase10_rated_song_cleanup.py` needed changes.

## Notes for NAS UAT

- Existing NAS queue rows have `source` NULL and are counted as vibe_fit.
- The live mix will NOT jump to 24/8/4/4 right after deploy. It converges in two steps:
  - The first refill after deploy fills the 30→40 deficit. Its 10 slots go to special shares first: popular gets 8, and the remaining 2 go to new_arrival (the tie-break winner over rediscovery). Any shortfall overflows to vibe_fit.
  - After that, each play drains one row, and its replacement goes to whichever share is furthest under target (new_arrival/rediscovery until they reach 4).
- UAT should check that the `refill shares:` log lines and the `/debug/suggestions` Queue mix trend toward 24/8/4/4. Exact counts are not expected on day one.
- Rediscovery rows are rated by design. Rating a track should never remove a rediscovery row from the queue.

## Deviations from Plan

None in production code. In the tests, each pool test seeds anchor tracks with a recent `last_viewed_at` so they are not rediscovery-eligible. That keeps the "all special pools empty" setup honest without stubs.

## TDD Gate Compliance

Warning: no standalone RED `test(...)` commits. Tests were written alongside the implementation and included in each task's commit.

## Known Stubs

None.

## Self-Check: PASSED

- FOUND: tests/test_phase11_share_refill.py, app/services/suggestions_service.py, tests/test_phase10_suggestion_filters.py
- FOUND commits: 48ef0f5, 1a8fa14
