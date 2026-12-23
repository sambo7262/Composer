# Phase 11: Share-Based Queue Mix — Context

**Gathered:** 2026-12-22 (from milestone discussion — share percentages and overflow rule locked by user; implementation details resolved by orchestrator from code inspection; no separate discuss-phase run)
**Status:** Ready for planning

<domain>
## Phase Boundary

Make every Suggestions refill build the queue from fixed shares of `SUGGESTIONS_TARGET_SIZE` (40): 60% unrated vibe-fit, 20% popular-unrated (by Phase 10 within-artist rank), 10% rediscovered 5★ favorites not played in 6+ months, 10% recently added. Any share that can't fill overflows to unrated vibe-fit. Tag each queued pick with its source share and show the mix on `/debug/suggestions`.

NOT in this phase: user-configurable shares, queue size changes, fuzzy dedupe, ENG-02, new LLM calls. The refill hot path stays SQL-only ($0).

**Ships with Phase 10 as a single deploy.** Do NOT push to `main` — push triggers GHA → Docker Hub → NAS. Phase 10 is executed and committed locally (see `.planning/phases/10-library-signals-suggestion-filters/*-SUMMARY.md` and `10-REVIEW.md`).
</domain>

<decisions>
## Implementation Decisions

### Source tagging (DEBUG-06 foundation)
- **D-01:** Add `SuggestionsMirror.source: Optional[str]` with values `vibe_fit`, `popular`, `rediscovery`, `new_arrival`, `discovery`. Existing DBs get the column via `app/database.py::_migrate_add_columns` (ALTER TABLE suggestionsmirror ADD COLUMN source TEXT) — NAS lesson: `create_all` won't add columns to an existing table. NULL (pre-existing rows) is treated as `vibe_fit` everywhere.
- **D-02:** Both mirror write sites set `source`: `suggestions_service._write_sql_refill_results_sync` (INSERT OR IGNORE INTO suggestionsmirror, ~L1267) from each pick's `source` key, and `suggestions_discovery` weekly LLM discovery insert (~L668) as `discovery`. `discovery` picks count toward the vibe-fit share (they are unrated taste-fit picks).

### Share targets & allocation (SUGG-21, SUGG-25)
- **D-03:** Constants in `suggestions_service.py`: `SUGGESTIONS_SHARE_POPULAR = 0.20`, `SUGGESTIONS_SHARE_REDISCOVERY = 0.10`, `SUGGESTIONS_SHARE_NEW_ARRIVAL = 0.10`; vibe-fit is the remainder. Per-share target slots = `round(share * SUGGESTIONS_TARGET_SIZE)` → 8 / 4 / 4, vibe-fit = 40 − 16 = 24. Rediscovery's 4 is a hard ceiling (user: "cap at 10%").
- **D-04:** Allocation is computed against the queue's CURRENT composition, not per batch (on-play refill usually has deficit 1). In `refill_mirror_sql`: count current mirror rows per source (NULL/`discovery` → vibe_fit); for each special share, `want = max(0, share_target − current_count)`. Allocate the deficit to special shares by largest `want` first (ties: popular, new_arrival, rediscovery), never exceeding `want`, then the rest to vibe-fit. Example: one vibe-fit track played → deficit 1, specials full → 1 vibe-fit pick; one rediscovery track played → 1 rediscovery pick.
- **D-05:** Overflow: if a special share's pool yields fewer picks than allocated, the shortfall is added to the vibe-fit allocation in the same refill (Phase 10's two-pass vibe-fit logic then fills it, including lazy fetch of unallocated vibes). Log one INFO line per refill: allocation and actual picks per share (e.g. `refill shares: vibe_fit=1/1 popular=0/0 rediscovery=0/0 new_arrival=0/0 overflow=0`).

### Share pools (SUGG-22, SUGG-23, SUGG-24)
All pools reuse Phase 10 filters and existing variety rules: exclude tracks already in the mirror, 30-day `SuggestionHistory` no-repeat (`SUGGESTIONS_TRACK_REPEAT_DAYS`), hard negative signals, song-key dedupe against the mirror + this batch (`song_keys_taken`), ≤2 per artist (`SUGGESTIONS_MAX_PER_ARTIST`) and 7-day artist cooldown via `select_diverse_picks` with shared `artist_counts` across every share in one refill. Audio features are NOT required for popular / rediscovery / new_arrival pools (new arrivals may not be analyzed yet).
- **D-06 Popular-unrated:** unrated (`user_rating IS NULL OR = 0`), song not rated on any album (Phase 10 rated-song filter), skip filter applied, `artist_popularity_rank IS NOT NULL AND artist_popularity_rank <= SUGGESTIONS_POPULAR_MAX_RANK` (= 3, "each artist's best-known songs"). Weighted toward rank 1 (e.g. order by rank then random; feed `select_diverse_picks` in that order). Never global `rating_count` ordering — user: "or it'll all be Coldplay".
- **D-07 Rediscovery:** `user_rating > 0` (library ratings are 5★ or unrated) AND (`last_viewed_at < now − 180 days` OR `last_viewed_at IS NULL`), least-recently-played first (NULL last), sample from the oldest ~100 for variety. The rated-song filter (SUGG-15) must NOT apply to this share; song-key dedupe against the mirror still applies. Skip filter not applied (rated tracks are wanted).
- **D-08 New arrival:** unrated, rated-song filter + skip filter, `added_at >= now − 30 days` (`SUGGESTIONS_NEW_ARRIVAL_DAYS = 30`), newest first with light randomization.
- **D-09:** Each pool lives in its own `_read_*_pool_sync` helper (SQL, called via `asyncio.to_thread`), returning the same pick-dict shape as `_read_top_n_unrated_for_vibe_sync` plus `source`. `vibe_id` NULL for non-vibe shares (check the debug page / Plex push tolerate NULL vibe_id).

### Rated tracks in the queue — protect rediscovery rows
- **D-10:** Phase 10 added paths that remove rated songs from the queue (`remove_rated_song_from_queue` on rating; one-shot `run_phase_10_suggestions_song_dedupe`). Rediscovery rows are rated by design. Rule: the rating hook only evicts rows when a track's rating changes to >0 for a song that was unrated-sourced (source != `rediscovery`); rediscovery rows are left alone. The one-shot Phase 10 migration runs before any rediscovery rows can exist on first boot, but guard it to skip `source = 'rediscovery'` anyway. Audit any other code that drains/filters mirror rows by `user_rating` (e.g. soft-negative sweep) and exempt rediscovery rows where needed.

### Batch ordering
- **D-11:** Shuffle each refill batch across shares before writing positions, so bootstrap / weekly large refills don't put all popular tracks in one block of the Plex playlist.

### Observability (DEBUG-06)
- **D-12:** `/debug/suggestions` (`app/routers/pages.py::read_debug_suggestions`, `app/templates/pages/debug_suggestions.html`) shows: a "Queue mix" summary (count per share vs target, e.g. `vibe_fit 24/24 · popular 8/8 · rediscovery 3/4 · new_arrival 4/4`) and a source column per queued row. Follow existing debug template styling (mobile-first, Tailwind utility classes already used on that page). No UI-SPEC: it's an internal debug surface extending an existing template.

### Claude's Discretion
- Exact helper names, plan split, wave structure.
- Whether allocation logic is a pure function (recommended: pure, unit-testable `allocate_share_slots(deficit, current_counts) -> Dict[str,int]`).
</decisions>

<canonical_refs>
## Canonical References

**Downstream agents MUST read these before planning or implementing.**

### Requirements & roadmap
- `.planning/REQUIREMENTS.md` — SUGG-21..25, DEBUG-06 (Phase 11)
- `.planning/ROADMAP.md` — Phase 11 success criteria + key concerns

### Phase 10 output (dependency)
- `.planning/phases/10-library-signals-suggestion-filters/10-0{1,2,3}-SUMMARY.md` — what exists now
- `.planning/phases/10-library-signals-suggestion-filters/10-REVIEW.md` — open advisory items (WR-01 queue drain when unrated tracks lack features; WR-04 discovery race)
- `app/services/song_key.py` — `song_key`, `read_rated_song_keys_sync`, `read_mirror_song_keys_sync`

### Code paths
- `app/models/suggestions.py::SuggestionsMirror` — add `source`
- `app/database.py::_migrate_add_columns` — ALTER TABLE pattern
- `app/services/suggestions_service.py` — `refill_mirror_sql` (allocation + vibe-fit two-pass), `select_diverse_picks`, `_read_top_n_unrated_for_vibe_sync`, `_write_sql_refill_results_sync` (~L1200-1290), `remove_rated_song_from_queue`, `run_phase_10_suggestions_song_dedupe`, `_soft_negative_sweep_sync`, `_count_skip_excluded_tracks_sync` (skip rule SQL), constants block near top
- `app/services/suggestions_discovery.py` — weekly discovery mirror insert (~L668)
- `app/services/event_handlers.py::handle_rating_changed` — rating hook calling `remove_rated_song_from_queue`
- `app/routers/pages.py::read_debug_suggestions` + `app/templates/pages/debug_suggestions.html`
- `app/models/track.py` — `artist_popularity_rank`, `rating_count`, `skip_count`, `added_at`, `last_viewed_at`, `user_rating`

### Project conventions
- `CLAUDE.md` Phase 5 conventions (asyncio.to_thread for sync DB/PlexAPI; lazy imports in hooks)
- Memory: SuggestionsMirror ↔ Plex sync model (deficit gate no-ops when count ≥ target); stalled queue = critical severity
</canonical_refs>

<specifics>
## Specific Ideas

- User decisions (2026-12-22): rediscovery "cap at 10%… all ratings are either 5 star or zero"; queue 40; popularity = "each artist's best known songs — not the 'best songs' or else it'll all be Coldplay"; skip count + new-music favoring liked; "love the set shares idea… anything you can't fill, add into unrated tracks".
- Testing happens on the NAS after the combined deploy; local baseline 14 known pre-existing failures (Py3.9 `.venv`).
</specifics>

<deferred>
## Deferred Ideas

- User-configurable share percentages / queue size > 40
- Showing per-pick source on the user-facing `/suggestions` page (debug only for now)
- ENG-02 played-but-not-rated nudge
</deferred>

---

*Phase: 11-share-based-queue-mix*
*Context gathered: 2026-12-22*
