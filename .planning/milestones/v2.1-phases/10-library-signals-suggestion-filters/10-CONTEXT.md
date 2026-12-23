# Phase 10: Library Signals + Suggestion Filters — Context

**Gathered:** 2026-12-22 (from milestone discussion — decisions locked by user; no separate discuss-phase run)
**Status:** Ready for planning

<domain>
## Phase Boundary

Store Plex popularity (`ratingCount`) and `skipCount` per track, derive a within-artist popularity rank, and make every Suggestions candidate path refuse already-rated songs (any album), duplicate song copies, and skip-heavy tracks. Raise the queue target from 30 to 40.

NOT in this phase: share-based mix (60/20/10/10), rediscovery of rated favorites, recently-added boost, per-share debug view — all Phase 11. The within-artist rank is computed here but only *consumed* in Phase 11. No UI work (the roadmap UI keyword gate false-positives on "quick"; there is no frontend scope).

**Ships with Phase 11 as a single deploy.** Do not push to `main` after this phase — push triggers GHA → Docker Hub → NAS.
</domain>

<decisions>
## Implementation Decisions

### Library signals (SYNC-05/06/07)
- **D-01:** Add `Track.rating_count: Optional[int]` (Plex `ratingCount` = Last.fm listener count) and `Track.skip_count: Optional[int]` (Plex `skipCount`). Map in `app/services/plex_client.py::_map_track` with defensive `getattr(t, "ratingCount", None)` / `getattr(t, "skipCount", None)` like the Phase 5 fields.
- **D-02:** Existing DBs get the columns via `app/database.py::_migrate_add_columns` (the established `ALTER TABLE track ADD COLUMN` path) — NAS lesson: new columns on existing DB must be migrated, `create_all` won't add them.
- **D-03:** No separate backfill job. `sync_service.run_sync` is a FULL paginated upsert every run (not delta), so the first post-deploy sync populates every track. `_upsert_tracks_sync` must update `rating_count` / `skip_count` on EXISTING rows (it currently only refreshes metadata fields), and set them on new rows.
- **D-04:** Within-artist popularity rank: `Track.artist_popularity_rank: Optional[int]` (1 = artist's most-listened track by `rating_count`; NULL when `rating_count` is NULL). Recomputed in one SQL pass (window function `ROW_NUMBER() OVER (PARTITION BY artist ORDER BY rating_count DESC)` — SQLite ≥3.25 supports it) at the end of `run_sync`, best-effort (failure must never break sync → analysis chain). Partition on the same normalized artist key the codebase uses for artist identity where practical. Never rank globally — user explicitly: "or it'll all be Coldplay".
- **D-05:** If `ratingCount`/`skipCount` turn out to be absent from `section.searchTracks` listing responses on the NAS, the fields stay NULL and every filter treats NULL as "no signal" (never excludes). Add a one-line post-sync log: count of tracks with non-null `rating_count` / `skip_count`, so NAS UAT can confirm Plex returns them.

### Song-level dedupe (SUGG-15/16/17/18)
- **D-06:** "Same song" = `(artist.strip().casefold(), title.strip().casefold())` — identical to `vibe_service._canonical_rating_keys_sync`. Extract/reuse one shared helper so vibe playlists and Suggestions can never disagree. Exact match only; fuzzy "(Remastered)"/"(Live)" stripping is explicitly deferred.
- **D-07:** SQLite `lower()` ≠ Python `casefold()` (non-ASCII). Do the rated-song exclusion in Python: load the set of rated song keys once per refill (`user_rating > 0`), drop candidates whose key is in it. Ratings in this library are 5★ or unrated.
- **D-08:** Apply the filter to EVERY candidate path: SQL refill (`_read_top_n_unrated_for_vibe_sync` → `select_diverse_picks` in `suggestions_service.py`) AND weekly LLM discovery pool (`suggestions_discovery._read_discovery_eligible_sync`). Since the filter runs post-query, make sure the pool is still large enough (TOP_N_PER_VIBE=400 gives headroom; discovery has `DISCOVERY_CANDIDATE_LIMIT`).
- **D-09:** No two copies of one song in the queue: when selecting picks, skip candidates whose song key is already in the mirror or already picked in this batch.
- **D-10:** On rating (`event_handlers.handle_rating_changed`, new_rating > 0): best-effort hook removes OTHER mirror rows with the same song key (and the rated track itself if queued) from `SuggestionsMirror` and from the Plex playlist via existing `remove_tracks_from_suggestions_playlist`, then `maybe_schedule_refill()`. Wrapped in try/except like the other hooks — never break the rating path. Lazy import pattern (tests monkeypatch via module attribute).
- **D-11:** One-shot cleanup on first deploy: `run_phase_10_suggestions_song_dedupe` gated by `MigrationLog` (phase_id `10-suggestions-song-dedupe`), mirroring `run_phase_08_3_trim_suggestions_mirror_to_target`. Removes queued rows whose song is rated anywhere, and duplicate song copies (keep oldest `added_at, id`). Pushes removal to Plex; Plex failure does NOT block the success stamp. Wire into `app/main.py` lifespan after 8.3, before event_bus.

### Skip filter (SUGG-19)
- **D-12:** Exclude an unrated candidate when `skip_count >= 2 AND skip_count >= view_count`. Constants in `suggestions_service.py` (`SUGGESTIONS_SKIP_MIN = 2`). NULL `skip_count` → not excluded. Applies to both refill and discovery pools. SQL-side is fine here (numeric).

### Queue size (SUGG-20)
- **D-13:** `SUGGESTIONS_TARGET_SIZE = 40`. Raising the target makes the deficit gate see a 10-track shortfall, so the next play / weekly tick refills — no migration needed. Verify every consumer follows the constant: `maybe_schedule_refill`, `refill_mirror_sql`, `_evict_oldest_mirror_rows_sync` cap in discovery, 8.3 trim, weekly prune/expire, and `suggestions_discovery` (imports the constant). Weekly discovery `WEEKLY_DISCOVERY_PICKS_RANGE = (3, 7)` scales ×4/3 → `(4, 9)`.

### Claude's Discretion
- Exact helper names/locations for the shared song-key function (suggest `app/services/vibe_helpers.py` or a small new module; avoid circular imports).
- Whether rank recompute lives in `sync_service` or a small helper module.
- Plan split / wave structure.
</decisions>

<canonical_refs>
## Canonical References

**Downstream agents MUST read these before planning or implementing.**

### Requirements & roadmap
- `.planning/REQUIREMENTS.md` — SYNC-05..07, SUGG-15..20 (Phase 10)
- `.planning/ROADMAP.md` — Phase 10 success criteria + key concerns

### Code paths (investigated 2026-12-22)
- `app/models/track.py` — Track model (add columns here)
- `app/database.py::_migrate_add_columns` — ALTER TABLE column-add pattern
- `app/services/plex_client.py::_map_track` — Plex → dict mapping (defensive getattr)
- `app/services/sync_service.py::run_sync`, `_upsert_tracks_sync` — full paginated upsert
- `app/services/suggestions_service.py` — constants (L73-99), `_read_top_n_unrated_for_vibe_sync` (~L917), `select_diverse_picks` (~L1090), `refill_mirror_sql` (~L1232), `remove_tracks_from_suggestions_playlist` (~L527), `run_phase_08_3_trim_suggestions_mirror_to_target` (~L1630, migration template)
- `app/services/suggestions_discovery.py::_read_discovery_eligible_sync` (~L328), `WEEKLY_DISCOVERY_PICKS_RANGE`
- `app/services/vibe_service.py::_canonical_rating_keys_sync` (~L253) — canonical song key
- `app/services/event_handlers.py::handle_rating_changed` (~L159) — rating hook site
- `app/main.py` — lifespan migration ordering (8.0 → 8.1 → 8.2 → 8.3 → event_bus)
- plexapi `audio.Track`: `ratingCount` (Last.fm listeners), `skipCount` — confirmed attributes

### Project conventions
- `CLAUDE.md` Phase 5 conventions (PlexAPI calls via `asyncio.to_thread`; module singletons; `INSERT OR IGNORE` dedupe)
- Memory: MigrationLog gate pattern; SuggestionsMirror ↔ Plex sync model (deficit gate no-ops when count ≥ target)
</canonical_refs>

<specifics>
## Specific Ideas

- User quote: popularity should surface "each artist's best known songs — not the 'best songs' or else it'll all be Coldplay".
- User's library: ~10k tracks, 460+ rated; ratings are 5★ or unrated.
- Testing happens on the NAS after the combined Phase 10+11 deploy; local test baseline has 14 known failures on main (Py3.9 venv).
</specifics>

<deferred>
## Deferred Ideas

- Fuzzy title matching for dedupe (strip remaster/live suffixes)
- Quality-aware choice of which copy to keep
- ENG-02 played-but-not-rated nudge (user deferred)
</deferred>

---

*Phase: 10-library-signals-suggestion-filters*
*Context gathered: 2026-12-22*
