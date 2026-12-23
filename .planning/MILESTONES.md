# Milestones

## v2.1 Suggestions Freshness — Shipped 2026-12-23

**Phases:** 2 (10, 11) — 6 plans
**Timeline:** 2026-12-22 → 2026-12-23 (2 days, 39 commits, 24 code/test files, +4,177 / −173)

### Delivered

The Suggestions queue became the main way to make the library feel fresh. It grew from 30 to 40 tracks and fills from fixed shares: 60% unrated vibe-fit, 20% popular-unrated (each artist's best-known songs), 10% rediscovered 5★ favorites unplayed 6+ months, 10% new arrivals. Already-rated songs, duplicate copies and skip-heavy tracks are never suggested.

### Key Accomplishments

1. **Library signals (Phase 10)** — Plex `ratingCount` (Last.fm listeners) and `skipCount` synced into Track; popularity ranked *within each artist* via a SQL window function (12,006 / 13,270 tracks ranked on the NAS).
2. **Song-level dedupe (Phase 10)** — `(artist, title)` casefold key excludes songs rated on any album; rating a track evicts its queued sibling copies; one-shot MigrationLog cleanup of the existing queue.
3. **Skip filter + size 40 (Phase 10)** — unrated tracks skipped ≥2 times and at least as often as played are excluded; two-pass vibe-fit refill with lazy vibe fetch prevents deficit-1 stalls.
4. **Share-based queue mix (Phase 11)** — refills allocate the deficit against the queue's current composition; shortfalls carry to the next under-target share, then to vibe-fit, then backfill from popular/new arrivals so the queue never stalls. Each queued row is tagged with its source.
5. **Observability (Phase 11)** — `/debug/suggestions` shows the queue mix vs target and a per-row source; `refill shares:` / `Library signals after sync:` / `discovery eligible pool:` log lines.
6. **Latent bug fixed** — 922 epoch-format `last_viewed_at` values normalized to ISO, which un-breaks the daily soft-negative sweep (it had never fired) and makes rediscovery possible.

### Known deferred items at close

5 human-UAT scenarios still pending observation on the NAS (see STATE.md Deferred Items): rating-evicts-copies, mix converges to 24/8/4/4, popular picks are per-artist hits, rediscovery picks are genuinely old (phase 10 #3, phase 11 #2-4). Open review advisories: discovery eviction ignores source (11 WR-01), `api_vibes` target=15 rescales shares (11 WR-03), INSERT OR IGNORE drops still pushed to Plex (11 WR-04). Two misleading log labels (`refill shares` allocated excludes carried slots; discovery `removed=N` is playlist size).

### Archives

- `.planning/milestones/v2.1-ROADMAP.md`
- `.planning/milestones/v2.1-REQUIREMENTS.md`

---

## v2.0 Music Companion — Shipped 2026-05-29

**Phases:** 7 (5, 6, 6.1, 6.2, 7, 7.1, 8) — 25 plans, ~49 tasks
**Timeline:** 2026-04-09 → 2026-05-29 (50 days)

### Delivered

Composer pivoted from a one-shot vibe-to-playlist generator into a continuous music companion. Your Plex star ratings are now the taste signal: rated tracks auto-organize into 3–7 named vibe playlists, and a continuously-refilling Suggestions queue + weekly LLM-driven discovery surfaces unrated tracks you'd probably like next. Lidarr-aware artist discovery brings net-new music into the library; mobile-first UI throughout.

### Key Accomplishments

1. **Plex Event Foundation (Phase 5)** — webhook + polling event ingest with `EventLog UNIQUE(dedupe_key)` race-free dedup; `RatingChanged` propagation end-to-end; AST-enforced `asyncio.to_thread` boundary for sync PlexAPI calls.
2. **Vibe Clustering + Setup Wizard (Phases 6 / 6.1 / 6.2)** — first-run wizard ends with 3–7 named `Composer · {name}` Plex playlists; rated tracks auto-slot within ~10s of rating in Plexamp; LLM-direct two-pass assignment replaced unreliable k-means membership; user-triggered re-cluster path + `/debug/vibes` diagnostic surface.
3. **Suggestions Queue + v1 Chat Retirement (Phase 7)** — continuous `Composer · Suggestions` Plex playlist drains and refills with taste-matched picks; SuggestionsMirror as source of truth; mobile-first navigational shell (bottom tab bar, `h-dvh`, safe-area-inset, 44px tap targets); v1 mood-chat retired.
4. **Cost Architecture Pivot (Phase 7.1)** — replaced Phase 7's per-play LLM ranking (~$0.05/play, $150/mo) with SQL refill against pre-computed `TrackVibe.distance` ($0 in hot path) + once-weekly LLM discovery cron (~$0.20/mo). 99% steady-state cost reduction. Cost meter relabeled to weekly framing.
5. **Lidarr Discovery + Polish (Phase 8)** — `/discover` page with vibe-grouped artist recommendations from ListenBrainz + MusicBrainz + LLM re-rank; one-click Add-to-Lidarr with stale-warning chip; auto-ingest of Lidarr arrivals through analyze → vibe-slot pipeline; vibe colors propagated across surfaces; home-page cost chip; `/debug/discovery` 5-section diagnostic surface; OPS-06 legacy-playlist guard.
6. **Mobile-first UI + Operational Surface** — `/library`, `/discover`, `/suggestions`, vibes home all portrait-first at 375px; all DB timestamps render in PT/PDT via `local_time` Jinja filter; SQLite `busy_timeout=5000` PRAGMA eliminates concurrent-write lock errors.

### Notes

- Phase 9 (Feed the Engine — bulk rating, play-rated nudge, Surprise Me) was **cut**. Suggestions queue + weekly discovery + Lidarr discovery already cover the "drive new music to be rated" loop. ENG-02 (played-but-not-rated nudge) is the only genuinely additive item and is captured for future v2.x consideration.
- 13 quick tasks shipped during v2.0 milestone (audit metadata flagged `unknown` due to missing frontmatter; all have SUMMARY.md on disk and are in production).
- v1.0 phases (1–4) shipped 2026-04-09 and remain in production; mood-chat UI surface retired in Phase 7 but data layer preserved.

### Archives

- `.planning/milestones/v2.0-ROADMAP.md`
- `.planning/milestones/v2.0-REQUIREMENTS.md`

---
