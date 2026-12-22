# Requirements: Composer — v2.1 Suggestions Freshness

**Defined:** 2026-12-22
**Core Value:** Your Plex stars are the truth. Composer turns them into living vibe playlists and a steady stream of personalized discoveries — without you having to describe a vibe each time.

**Milestone goal:** Make the `Composer · Suggestions` queue the main source of freshness — a deliberate mix of unrated vibe-fit tracks, each artist's best-known unrated songs, forgotten 5★ favorites, and new arrivals — with no duplicate or already-rated songs. Ships as a single deploy.

**Locked context (user decisions 2026-12-22):**
- Ratings are effectively binary in this library: 5★ or unrated.
- Popularity must be ranked **within each artist**, never by global listener count ("or it'll all be Coldplay").
- Unrated vibe-fit tracks stay the majority (rating-loop north star) and absorb any shortfall from other shares.
- Existing variety rules (≤2 per artist, 7-day artist cooldown, 30-day no-repeat, 14-day expiry of unplayed picks) keep applying across every share.

## v2.1 Requirements

### Library Signals

- [x] **SYNC-05**: Library sync stores each track's Plex popularity (`ratingCount`, Last.fm listeners) and `skipCount` on the Track row; both are nullable and default safely when Plex omits them.
- [x] **SYNC-06**: Popularity and skip counts are refreshed for every track on each library sync (sync is a full paginated upsert, so the first post-deploy sync backfills the whole library — no separate backfill job); the upsert updates these fields on existing rows, not just new ones.
- [x] **SYNC-07**: Each track has a within-artist popularity rank (its position among that artist's tracks by `ratingCount`), recomputed after sync, so "popular" means "one of this artist's best-known songs" regardless of how big the artist is.

### Suggestion Filters

- [x] **SUGG-15**: A track is never suggested if the same song (normalized artist + title, matching the existing vibe-playlist canonical key) is rated on any album.
- [x] **SUGG-16**: The queue never holds two copies of the same song (normalized artist + title) at once.
- [x] **SUGG-17**: When the user rates a track, any other copy of that song still in the queue is removed from `SuggestionsMirror` and from the Plex `Composer · Suggestions` playlist.
- [x] **SUGG-18**: On the first v2.1 deploy, a one-shot `MigrationLog`-gated cleanup removes queued tracks that violate SUGG-15/16 from the mirror and Plex.
- [x] **SUGG-19**: Unrated tracks the user keeps skipping are excluded from suggestions (default threshold: `skipCount ≥ 2` and skips ≥ plays; constant, tunable later).

### Queue Size & Mix

- [x] **SUGG-20**: Suggestions queue target size is 40 (up from 30); refill, eviction cap, weekly prune, and weekly discovery pick count all follow the new target.
- [x] **SUGG-21**: Refill fills the queue by set shares of the target: 60% unrated vibe-fit, 20% popular-unrated, 10% rediscovered favorites, 10% recently added.
- [x] **SUGG-22**: Popular-unrated picks come from unrated tracks ranked near the top of their own artist (per SYNC-07), sampled with weight toward higher within-artist rank.
- [x] **SUGG-23**: Rediscovered-favorite picks are rated tracks not played in 6+ months (by `last_viewed_at`), least-recently-played first; this share is capped at 10%.
- [x] **SUGG-24**: Recently-added picks are unrated tracks added to the library in the last 30 days (by `added_at`), so new Lidarr arrivals reach the queue.
- [x] **SUGG-25**: Any share that can't fill its slots (not enough eligible tracks) hands the remainder to unrated vibe-fit, so the queue always reaches target when the library allows.

### Observability

- [x] **DEBUG-06**: Each queued pick records which share it came from, and the Suggestions debug surface shows the current mix (count per share), so NAS UAT can confirm the shares and overflow behaviour.

## Future Requirements

- **ENG-02**: Played-but-not-rated nudge (`viewCount ≥ 5 AND user_rating = 0`) on vibes home with Plexamp deeplink — deferred again by user choice 2026-12-22.
- Fuzzy song matching (strip "(Remastered…)", "(Live)" etc.) for SUGG-15/16 — exact normalized match first.
- Queue size above 40 / user-configurable share percentages.

## Out of Scope

| Item | Reason |
|------|--------|
| Global popularity ranking | Skews every pick toward mega-artists; user explicitly rejected |
| Rating tiers below 5★ in rediscovery | Library ratings are binary (5★ or unrated) |
| New LLM calls in the refill hot path | Phase 7.1 cost architecture keeps refill SQL-only ($0) |
| Quality-aware dedupe (pick best bitrate copy) | Not needed to stop duplicates; separate concern |

## Traceability

| Requirement | Phase | Status |
|-------------|-------|--------|
| SYNC-05 | Phase 10 | Complete |
| SYNC-06 | Phase 10 | Complete |
| SYNC-07 | Phase 10 | Complete |
| SUGG-15 | Phase 10 | Complete |
| SUGG-16 | Phase 10 | Complete |
| SUGG-17 | Phase 10 | Complete |
| SUGG-18 | Phase 10 | Complete |
| SUGG-19 | Phase 10 | Complete |
| SUGG-20 | Phase 10 | Complete |
| SUGG-21 | Phase 11 | Complete |
| SUGG-22 | Phase 11 | Complete |
| SUGG-23 | Phase 11 | Complete |
| SUGG-24 | Phase 11 | Complete |
| SUGG-25 | Phase 11 | Complete |
| DEBUG-06 | Phase 11 | Complete |

**Coverage:** 15/15 requirements mapped ✓
