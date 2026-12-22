# Roadmap: Composer

## Milestones

- ✅ **v1.0 Mood-to-Playlist** — Phases 1–4 (shipped 2026-04-10)
- ✅ **v2.0 Music Companion** — Phases 5–8 + 6.1 / 6.2 / 7.1 (shipped 2026-05-29)
- 🚧 **v2.1 Suggestions Freshness** — Phases 10–11 (in progress)

Full phase detail for each shipped milestone is archived under `.planning/milestones/`.

## Shipped Phases

<details>
<summary>✅ v1.0 Mood-to-Playlist (Phases 1–4) — shipped 2026-04-10</summary>

- [x] **Phase 1: Foundation, Configuration & Deployment** — Docker container, CI/CD to Docker Hub, settings page, security patterns (2026-04-09)
- [x] **Phase 2: Library Sync** — Full Plex music library synced to local SQLite with delta updates (2026-04-09)
- [x] **Phase 3: Audio Feature Extraction** — Essentia analyzes local audio files for energy, tempo, danceability, valence (2026-04-09)
- [x] **Phase 4: Playlist Generation** — Mood-to-playlist pipeline (2026-04-10) *(retired in v2.0; capabilities absorbed)*

Archive: [`.planning/milestones/v2.0-ROADMAP.md`](milestones/v2.0-ROADMAP.md) (v1.0 was carried forward inline into the v2.0 archive)

</details>

<details>
<summary>✅ v2.0 Music Companion (Phases 5, 6, 6.1, 6.2, 7, 7.1, 8) — shipped 2026-05-29</summary>

- [x] **Phase 5: Plex Event Foundation + Rating Sync** — webhook + polling event ingest, dedupe, RatingChanged propagation (2026-05-10)
- [x] **Phase 6: Vibe Clustering + Setup Wizard** — first-run wizard ends with 3–7 named vibe playlists in Plex, auto-slotting on rating (2026-05-13)
- [x] **Phase 6.1: Vibe Wizard Foundations** (INSERTED) — server-led k-means membership + user-typed vibe names (2026-05-13)
- [x] **Phase 6.2: LLM-Direct Vibe Assignment** (INSERTED) — replaced k-means membership with LLM-direct two-pass assignment (2026-05-12)
- [x] **Phase 7: Suggestions Queue + v1 Chat Retirement** — continuous Composer · Suggestions queue, vibes home as landing page, v1 chat retired (2026-05-14)
- [x] **Phase 7.1: Suggestions Cost Architecture** (INSERTED) — SQL refill + weekly LLM discovery; steady-state cost from ~$150/mo → ~$0.20/mo (2026-05-16)
- [x] **Phase 8: Lidarr Discovery + Polish** — taste-aware artist discovery, one-click add to Lidarr, auto-ingest, mobile-first polish (2026-05-17)
- ❌ **Phase 9: Feed the Engine** — **cut** (covered by Suggestions queue + weekly discovery + Lidarr discovery)

Archives: [`v2.0-ROADMAP.md`](milestones/v2.0-ROADMAP.md), [`v2.0-REQUIREMENTS.md`](milestones/v2.0-REQUIREMENTS.md)

</details>

## Milestone v2.1: Suggestions Freshness

**Goal:** Make the `Composer · Suggestions` queue the main source of freshness — a deliberate mix of unrated vibe-fit tracks, each artist's best-known unrated songs, forgotten 5★ favorites, and new arrivals — with no duplicate or already-rated songs. Both phases ship together in a single deploy.

**Numbering note:** Phase 9 was cut at v2.0 close, so v2.1 starts at Phase 10.

### Phases

- [x] **Phase 10: Library Signals + Suggestion Filters** — sync popularity/skip counts, within-artist popularity rank, song-level dedupe, skip filter, queue size 40 (completed 2026-12-22)
- [x] **Phase 11: Share-Based Queue Mix** — 60/20/10/10 set-share refill with overflow to unrated vibe-fit, rediscovery, new-arrival boost, per-share debug view (completed 2026-12-22)

### Phase 10: Library Signals + Suggestion Filters

**Goal**: Composer knows each track's popularity within its artist and how often it's skipped, and the Suggestions queue never contains already-rated songs, duplicate copies, or skip-heavy tracks — at a target size of 40
**Depends on**: v2.0 Phase 7.1 (SQL refill + weekly discovery) and quick 261128-ee3 (variety rules, prune, duplicate-playlist fixes)
**Requirements**: SYNC-05, SYNC-06, SYNC-07, SUGG-15, SUGG-16, SUGG-17, SUGG-18, SUGG-19, SUGG-20
**Success Criteria** (what must be TRUE):

  1. After the deploy and first sync, tracks show non-null popularity and skip counts where Plex has them, and each artist's most-listened tracks hold the top within-artist ranks
  2. No song the user has rated on any album (normalized artist + title) appears in `Composer · Suggestions`, and no song appears twice in the queue
  3. Rating a track in Plexamp removes any other copy of that song from the queue (mirror + Plex) within one event cycle
  4. Unrated tracks skipped ≥2 times (and at least as often as played) stop appearing in the queue
  5. The queue refills to 40 tracks, and weekly prune/discovery respect the new target

**Plans**: 3 plans
Plans:
**Wave 1**

- [x] 10-01-PLAN.md — Track rating_count/skip_count/artist_popularity_rank: migration, Plex mapping, upsert refresh, post-sync rank + log (SYNC-05/06/07)

**Wave 2** *(blocked on Wave 1 completion)*

- [x] 10-02-PLAN.md — Shared song-key module; refill + discovery filters (rated song, dedupe, skip), target 40, picks range (4, 9) (SUGG-15/16/19/20)

**Wave 3** *(blocked on Wave 2 completion)*

- [x] 10-03-PLAN.md — Rating hook removes queued sibling copies; one-shot MigrationLog song-dedupe cleanup (SUGG-17/18)

**Key Concerns**:

  - Sync is delta-only — popularity/skip backfill must be a one-shot `MigrationLog`-gated job (see project MigrationLog pattern) and must not block startup on a ~10k-track library; batch PlexAPI calls via `asyncio.to_thread`.
  - `ratingCount`/`skipCount` may be absent on partial PlexAPI objects — use defensive `getattr` like the Phase 5 fields.
  - Reuse the `_canonical_rating_keys_sync` normalization (casefold + strip) so vibe playlists and Suggestions agree on what "same song" means; SQLite `lower()` ≠ Python `casefold()` — filter in Python or register a SQL function.
  - Schema change needs the startup column-add migration path (prior NAS lesson: new columns on an existing DB).

### Phase 11: Share-Based Queue Mix

**Goal**: Every refill builds the queue from fixed shares — 60% unrated vibe-fit, 20% popular-unrated (by within-artist rank), 10% rediscovered 5★ favorites unplayed 6+ months, 10% recently added — with any shortfall flowing to unrated vibe-fit, and the user can see the mix
**Depends on**: Phase 10 (popularity rank, skip filter, dedupe, target size)
**Requirements**: SUGG-21, SUGG-22, SUGG-23, SUGG-24, SUGG-25, DEBUG-06
**Success Criteria** (what must be TRUE):

  1. A full refill to 40 yields roughly 24 / 8 / 4 / 4 picks across the four shares when each pool has enough eligible tracks
  2. Popular-unrated picks come from many different artists (each artist's own top tracks), not dominated by a few large artists
  3. Rediscovered picks are only rated tracks unplayed for 6+ months, never more than 10% of the queue
  4. When a share's pool is empty (e.g. no new arrivals in 30 days), the queue still reaches 40 with unrated vibe-fit picks
  5. The Suggestions debug surface shows each pick's source share and the current count per share

**Plans**: 3 plans
Plans:
**Wave 1**

- [x] 11-01-PLAN.md — SuggestionsMirror.source column + migration + tagged write sites; share constants, pure allocate_share_slots, popular/rediscovery/new-arrival pool readers (SUGG-21..24, DEBUG-06)

**Wave 2** *(blocked on Wave 1 completion)*

- [x] 11-02-PLAN.md — Share-aware refill_mirror_sql: allocation vs current mix, overflow to vibe-fit, shuffle, per-share log; rediscovery rows protected from rated-song eviction (SUGG-21..25)
- [x] 11-03-PLAN.md — /debug/suggestions queue mix (count vs target per share) + per-row source (DEBUG-06)

**Key Concerns**:

  - Refill hot path stays SQL-only — no LLM calls (Phase 7.1 cost architecture).
  - Variety rules (≤2/artist, 7-day artist cooldown, 30-day no-repeat, 14-day expiry) and Phase 10 filters apply across all shares, not just vibe-fit.
  - On-play refill usually adds 1 track — share targets must be computed against the queue's current composition (fill the most under-represented share), not per-refill batch.
  - Rated picks don't feed the rating loop — the 10% cap is a hard ceiling.
  - Needs a share/source column on `SuggestionsMirror` (startup column-add migration); existing rows default to vibe-fit.

## Progress

| Phase | Milestone | Plans | Status |
|-------|-----------|-------|--------|
| 10. Library Signals + Suggestion Filters | 3/3 | Complete   | 2026-12-22 |
| 11. Share-Based Queue Mix | 3/3 | Complete   | 2026-12-22 |

Deferred: ENG-02 (played-but-not-rated nudge) — user chose to keep it out of v2.1.
