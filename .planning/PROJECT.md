# Composer

## What This Is

A self-hosted music companion that turns your Plex star ratings into a continuously curated listening experience. Composer uses your rated tracks as a taste signal: it auto-organizes them into a small set of "vibe" playlists, and it surfaces unrated tracks from your library that you'd probably like next. It runs as a Docker container alongside Plex/Plexamp and Lidarr.

## Core Value

Your Plex stars are the truth. Composer turns them into living vibe playlists and a steady stream of personalized discoveries — without you having to describe a vibe each time.

## Current State

**Last shipped:** v2.1 Suggestions Freshness (2026-12-23) — 2 phases, 6 plans.

Composer is a continuous music companion built around Plex `userRating` as the taste signal. Rated tracks auto-organize into 3–7 named vibe playlists; a 40-track Suggestions queue refills from fixed shares (60% unrated vibe-fit, 20% each artist's best-known unrated songs, 10% forgotten 5★ favorites, 10% new arrivals) with no already-rated, duplicate, or skip-heavy songs; weekly LLM-driven discovery and Lidarr-aware artist discovery bring in new music. Mobile-first portrait UI throughout. Running in production on user's Synology NAS.

## Next Milestone Goals

Not yet defined — start with `/gsd-new-milestone`. Candidates:
- **ENG-02 (played-but-not-rated nudge)** — deferred twice by user choice (v2.0 close, 2026-12-22).
- Observe v2.1 on the NAS (share mix convergence, popular-pick quality) and tune shares / queue size (user open to > 40).
- v2.1 review advisories: discovery eviction ignores source; `api_vibes` target=15 rescales shares; misleading `refill shares` / discovery `removed=` log labels.

**Key context:**
- User has 460+ rated tracks (and growing) across a ~10k-track Plex library
- Rating happens in Plexamp during normal listening; Composer reads that signal, never overrides it
- Composer manages only its own playlists; existing Plex playlists stay untouched
- Anthropic Claude is the LLM (replaced Ollama mid-v1); used sparingly for vibe clustering and weekly discovery only ($0 LLM cost in hot path after Phase 7.1)

## Requirements

### Validated

Shipped in v1.0 (phases 1–4):

- [x] App deploys as a single Docker container with compose YAML, built via GitHub Actions and published to Docker Hub (Phase 1)
- [x] In-app settings page configures Plex, Anthropic, and Lidarr credentials; secrets never displayed or returned in API responses after entry (Phase 1)
- [x] Plex media directory mounted read-only for Essentia analysis; configuration persisted across container restarts (Phase 1)
- [x] Plex music library syncs to local SQLite with paginated initial sync, delta updates, and background progress (Phase 2)
- [x] Track metadata captured: title, artist, album, genre, year, duration, ratingKey (Phase 2)
- [x] Background analysis pipeline runs APScheduler-driven sync on a configurable interval (Phase 2)
- [x] Essentia extracts audio features (energy, tempo, danceability, valence) from local files with pause/resume and per-track caching (Phase 3)
- [x] Mood-to-playlist chat pipeline: natural-language description → LLM-derived feature criteria → scored library tracks → editable playlist → push to Plex (Phase 4) *(retiring in v2.0; capabilities absorbed into vibe + suggestions model)*

Shipped in v2.0 (phases 5–8):

- [x] Sync Plex `userRating` per track via webhook + polling fallback + manual refresh (Phase 5)
- [x] AI-cluster the rated set into 3–7 vibes via guided wizard; user names/edits/finalizes (Phase 6 / 6.1 / 6.2 — LLM-direct two-pass assignment)
- [x] Auto-slot newly-rated tracks into matching vibes within ~10s; cap=2 vibes per track (Phase 6)
- [x] Manage one Plex playlist per vibe under `Composer · {name}` namespace (Phase 6)
- [x] Continuous "Composer · Suggestions" Plex playlist (default 30 tracks) drains and refills (Phase 7)
- [x] SQL-driven refill against `TrackVibe.distance` ($0 in hot path) + once-weekly LLM discovery (Phase 7.1)
- [x] Auto-ingest Lidarr arrivals into Essentia analysis + vibe scoring (Phase 8)
- [x] `/discover` page with taste-aware artist recommendations; one-click Add-to-Lidarr (Phase 8)
- [x] Mobile-first portrait UI across `/vibes`, `/suggestions`, `/discover`, `/library`, `/settings` (Phases 7 + 8)
- [x] v1 mood-chat UI retired; vibes home is the landing page (Phase 7)
- [x] Lidarr connection-test bug fixed (Phase 8)

Shipped in v2.1 (phases 10–11):

- [x] Plex popularity (`ratingCount`) and `skipCount` synced; popularity ranked within each artist (Phase 10)
- [x] Never suggest a song rated on any album; no duplicate song copies in the queue; rating evicts queued copies (Phase 10)
- [x] Skip-heavy unrated tracks excluded; Suggestions target size 40 (Phase 10)
- [x] Share-based refill 60/20/10/10 with overflow to unrated vibe-fit; rediscovery capped at 10% (Phase 11)
- [x] `/debug/suggestions` queue mix + per-row source (Phase 11)

### Active

None — next milestone not yet defined (`/gsd-new-milestone` creates a fresh `.planning/REQUIREMENTS.md`).

### Out of Scope

- Multi-user / authentication — single-user personal tool
- Mobile app — web-only (mobile-first responsive web is the answer)
- In-app playback — Plex/Plexamp handles it
- Manual audio fingerprinting — Essentia handles feature extraction
- Automatic artist downloading — Lidarr handles downloads after add
- Mood-chat / on-demand vibe-to-playlist generation — retired in v2.0; companion model replaces it
- Generation history UI — continuous queue model makes a "history of generated playlists" obsolete
- Browsing or analyzing existing Plex playlists not created by Composer — hands-off principle
- Suggesting additions to user-created Plex playlists — Composer only manages its own
- Spotify integration — deferred; Essentia covers audio feature needs
- Cloud LLM provider switching — Anthropic locked in for v2.0
- Re-clustering vibes on a schedule — only on user request

## Context

- User has 10k+ tracks managed by Lidarr, served by Plex/Plexamp on a Synology DS423+ (Intel Celeron J4125, 32GB RAM, amd64)
- All NAS apps share the `synobridge` Docker network; remote access via Tailscale (no public auth/HTTPS in app)
- Plex library is the system of record for tracks AND for star ratings (Composer reads, never writes ratings)
- v1.0 shipped a working mood-chat playlist generator (phases 1–4); v2.0 reorients around the rated-tracks taste signal
- Anthropic Claude replaced Ollama late in v1.0 — current LLM stack is Claude API (Sonnet 4.6 default, configurable)
- Essentia analysis pipeline already extracts energy/tempo/danceability/valence and caches in SQLite — reused as-is in v2.0

## Constraints

- **Deployment**: Must run as a single Docker container with compose YAML, alongside the existing arr stack
- **Security**: API keys must never be exposed in UI or API responses after initial configuration
- **Dependencies**: Requires Plex server (with Plex Pass for webhooks; polling fallback otherwise), Lidarr instance, Anthropic API key
- **CPU**: No global library re-scoring under any code path — scores compute lazily per-event, cached in SQLite
- **LLM cost**: Stay under ~$5/year of Anthropic spend in normal use (event-driven generation, prompt-cached taste profile)
- **Mobile-first**: Every new v2 UI surface must be designed portrait-first; legacy screens get responsive pass

## Key Decisions

| Decision | Rationale | Outcome |
|----------|-----------|---------|
| Spotify API for audio features | Best data quality for energy/tempo/mood classification; free dev tier available | Replaced — Essentia (local, self-hosted) used instead from v1 onward |
| AI + Spotify combined approach | AI interprets natural language moods, Spotify features do quantitative filtering | Reframed in v2.0 — LLM clusters rated taste; audio features score candidates |
| Single Docker container | Matches existing deployment pattern, simple compose YAML alongside arr stack | Validated v1.0 |
| GitHub Actions → Docker Hub | CI/CD pipeline for image builds, standard for self-hosted app distribution | Validated v1.0 |
| One-click Lidarr add (not full auto) | User stays in control of what gets added, but friction is minimal | Carries to v2.0 |
| Anthropic Claude over Ollama | Quality/latency on a low-power NAS CPU made local LLM impractical for ranking | Validated v1.0 (mid-milestone) |
| v2.0: Rated tracks as taste signal | Solves v1 flaws — finite vibes, no preference signal — by anchoring everything to user-validated stars | Locked v2.0 |
| v2.0: Tiered similarity (LLM for clusters/ranking, distance for slotting) | Quality where it matters, cheap CPU/cost everywhere else; no global rescoring | Locked v2.0 |
| v2.0: Event-driven (no scheduled refreshes) | Composer Suggestions only generates the delta when you actually consume a track; near-zero idle cost | Locked v2.0 |
| v2.0: Hybrid vibe clustering | AI proposes 3–7 clusters from rated set; user names/edits/finalizes; persistent thereafter | Locked v2.0 |
| v2.0: Plex webhooks primary, polling fallback | Plex Pass holders get instant updates; everyone else still works via polling | Locked v2.0 |
| v2.0: Hands-off existing Plex playlists | Composer only manages its own (vibes + Suggestions); never touches user-created playlists | Locked v2.0 |
| v2.0: Mobile-first | Primary access pattern is phone in portrait; design constraint for every new screen | Locked v2.0 |
| v2.0: Retire v1 mood-chat | Companion model replaces it; cleaner mental model, no two-mode UX | Locked v2.0 |
| v2.1: Set-share Suggestions fill | Freshness without drowning the rating loop; unrated vibe-fit stays the majority and absorbs any shortfall | ✓ Good — shipped v2.1; NAS confirms overflow keeps queue at 40 |
| v2.1: Popularity ranked within artist | Global Last.fm counts would make every pick a mega-artist; per-artist rank surfaces each artist's best-known songs | ✓ Shipped v2.1 — 12,006/13,270 tracks ranked; pick quality pending observation |
| v2.1: Normalize epoch `last_viewed_at` to ISO | Mixed formats broke string date comparisons (soft-negative sweep never fired) | ✓ Good — 922 rows normalized at first boot |

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase transition** (via `/gsd-transition`):
1. Requirements invalidated? → Move to Out of Scope with reason
2. Requirements validated? → Move to Validated with phase reference
3. New requirements emerged? → Add to Active
4. Decisions to log? → Add to Key Decisions
5. "What This Is" still accurate? → Update if drifted

**After each milestone** (via `/gsd-complete-milestone`):
1. Full review of all sections
2. Core Value check — still the right priority?
3. Audit Out of Scope — reasons still valid?
4. Update Context with current state

---
*Last updated: 2026-12-23 after v2.1 milestone*
