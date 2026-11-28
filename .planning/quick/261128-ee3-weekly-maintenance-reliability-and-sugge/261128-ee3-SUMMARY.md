---
status: complete
quick_id: 261128-ee3
completed_at: 2026-11-28
---

# Quick Task 261128-ee3: weekly maintenance reliability + suggestions freshness

## One-liner
Fixes the recurring Sunday "database is locked" failure, the weekly prune that
silently stopped removing tracks, and stale same-artist suggestions.

## Changes
**Lock error**
- `sync_scheduler.schedule_weekly_maintenance`: Sun 03:00 → **05:00 UTC** (03:00
  is the daily library sync + Essentia analysis chain; 04:00 is soft-negative
  sweep). Added coalesce/misfire_grace_time/max_instances.
- `_weekly_maintenance_tick(attempt=1)`: collects "is locked" errors from every
  step (incl. discovery's swallowed status) → `_schedule_weekly_lock_retry`
  (DateTrigger +10 min, max 3 attempts).
- `database.py`: busy_timeout 5000 → 30000. Test now asserts against the
  production engine (old test read sqlite3's built-in 5000 default).
- UI next-tick chip + debug page copy → 05:00 UTC (9 PM PST / 10 PM PDT Sat).

**Prune**
- New `plex_playlist_service.remove_rating_keys_from_playlist_sync`: matches
  the playlist's own items by ratingKey (no per-track library `fetchItem`,
  which 404'd on vanished tracks and aborted the whole removal); batch with
  per-item fallback. Used by prune AND `remove_tracks_from_suggestions_playlist`.

**Freshness**
- Weekly step 0 `expire_and_refresh_suggestions`: mirror rows > 14 days are
  expired and refilled; prune then removes them from Plex.
- `select_diverse_picks`: rank-weighted (1/√rank) random order over top 400
  (was uniform over top 100); ≤2 per artist across the queue; 7-day artist
  cooldown; relaxed passes keep small libraries filled.
- Track no-repeat window 14 → 30 days.
- Discovery pool: SQL scans 5000 eligible, `_artist_spread_sample` takes a
  random ≤2-per-artist 200, returned in SQL order (trimmer unaffected).

## Verification
- 14 new tests (lock retry ×3, vanished-track prune, per-item fallback,
  diverse picks ×5, expiry, artist-spread ×3); updated removal/cron/timeout/LA tests.
- Full suite: 971 passed, 14 failed — the identical 14 fail on clean `main`
  (local Python 3.9 env: audio_analyzer, chat_service, sync_api, sync_service,
  3 scheduler start/stop, REQUIREMENTS.md doc check). No regressions.

## NAS UAT checklist
- Logs on Sun ~05:00 UTC: "expire_and_refresh_suggestions: expired N", prune
  "removed=N" with N > 0 the first week, no lock errors (or a "retrying at" line).
- Composer · Suggestions shows a broad artist mix; ≤2 tracks per artist.
- /debug/discovery "Run tick now" still works.

## Follow-up (same day): duplicate "Composer · Suggestions" playlists
User clarified the prune complaint: repeated runs left ~4 Suggestions
playlists in Plex. Root cause: `update_playlist_items._add_items` fetched each
track via `fetchItem`; a stale track key 404'd, and refill / discovery /
prune self-heal matched "not found"/"404" as "playlist deleted" and created a
new playlist while the old one still existed.
- `_add_items` skips NotFound tracks (they surface as `silently_dropped`).
- `_materialize_suggestions_plex_playlist` is idempotent: reuses the
  registered playlist if it exists, else adopts any exact-title copy; creates
  only if none; non-NotFound errors never create.
- Weekly step 1b `delete_duplicate_suggestions_playlists`: deletes exact-title
  copies other than the registered one, only after confirming the registered
  playlist exists.
- 7 new tests. Full suite 978 passed / same 14 baseline failures.
- NAS: after "Run tick now", log line "Deleted N duplicate 'Composer · Suggestions'".
