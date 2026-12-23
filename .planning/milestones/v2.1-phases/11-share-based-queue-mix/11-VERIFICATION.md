---
phase: 11-share-based-queue-mix
verified: 2026-12-22T00:00:00Z
status: human_needed
score: 6/6 must-haves verified (code level); live-NAS confirmation pending
human_verification:
  - test: "After the combined Phase 10+11 deploy, open /debug/suggestions and watch Queue mix over several plays/refills"
    expected: "Mix converges toward ~24/8/4/4 (vibe_fit/popular/rediscovery/new_arrival) at target 40; legacy NULL-source rows show as vibe_fit (legacy); queue always reaches target"
    why_human: "Needs the live Plex library, real last_viewed_at/added_at data and artist_popularity_rank"
  - test: "Confirm rediscovery rows appear only for 5-star-ish rated tracks not played in 6+ months, and new_arrival rows are <=30 days old"
    expected: "Rationale strings match library facts"
    why_human: "Depends on real library data"
---

# Phase 11: Share-based queue mix Verification Report

**Goal:** Every refill builds the queue from fixed shares (60/20/10/10), shortfall flows to unrated vibe-fit, user can see the mix.
**Re-verification:** No, initial.

## Truths

| # | Requirement | Status | Evidence |
|---|---|---|---|
| 1 | SUGG-21 fixed shares 60/20/10/10 | VERIFIED | `SUGGESTIONS_SHARE_*` constants, `share_targets()`/`allocate_share_slots()` in app/services/suggestions_service.py (~L116-1140); `refill_mirror_sql` allocates from current per-source counts (`_read_mirror_source_counts_sync`) |
| 2 | SUGG-22 popular by within-artist rank | VERIFIED | `_read_popular_unrated_pool_sync`: unrated, `artist_popularity_rank <= max`, ORDER BY rank ASC, RANDOM(); never global rating_count. Note: weighting is rank-ordered pool then random diverse pick, not an explicit weighted sampler (minor) |
| 3 | SUGG-23 rediscovery rated, 6+ months, least-recent first, capped 10% | VERIFIED | `_read_rediscovery_pool_sync` (`user_rating>0`, `last_viewed_at < 180d cutoff` or NULL, oldest first, NULLs last). Cap enforced via want = target - current; never used in CR-03 backfill. Note: never-played rated tracks (NULL) are included, last in order |
| 4 | SUGG-24 new arrivals unrated, 30 days by added_at | VERIFIED | `_read_new_arrival_pool_sync`, `added_at >= cutoff`, newest first, skip-heavy excluded |
| 5 | SUGG-25 shortfall to vibe-fit, queue reaches target | VERIFIED (with refinement) | Shortfall carries to next under-target special share, then overflows to vibe-fit (`overflow = carry`, `vibe_target = alloc + overflow`), then popular/new_arrival backfill if vibe-fit dry. Intent (queue reaches target, vibe-fit absorbs shortfall) is met; the CR-02/CR-03 refinement departs slightly from literal wording but is stricter on reaching target. `test_no_stall_all_special_pools_empty` passes |
| 6 | DEBUG-06 source recorded and mix visible | VERIFIED | Source persisted to `suggestionsmirror.source` in insert (L1549-1560); `/debug/suggestions` in app/routers/pages.py builds `queue_mix` (count/target per share, NULL -> vibe_fit) and app/templates/pages/debug_suggestions.html renders "Queue mix" and per-row source |

## Requirements Coverage

SUGG-21..24 and DEBUG-06 claimed by 11-01; SUGG-21..25 by 11-02; DEBUG-06 by 11-03. All six IDs appear in REQUIREMENTS.md (marked Complete, mapped to Phase 11). No orphans.

## Tests

`.venv/bin/python -m pytest tests/test_phase11_share_refill.py tests/test_phase11_share_pools.py tests/test_pages_debug_suggestions.py`: 71 passed.

## Anti-patterns

No TBD/FIXME/XXX debt markers found in the verified code paths. Per-loop `asyncio.Lock` serializes refill (WR-02). Remaining advisory items in 11-REVIEW.md (WR-01 discovery eviction ignores source, WR-03, WR-04, IN-*) are non-blocking.

## Gaps

None. Status is human_needed only because live-NAS confirmation of the converged mix is required (per project testing topology).
