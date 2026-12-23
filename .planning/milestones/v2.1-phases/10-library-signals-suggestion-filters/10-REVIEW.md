---
phase: 10-library-signals-suggestion-filters
reviewed: 2026-12-22T21:55:03Z
depth: standard
files_reviewed: 10
files_reviewed_list:
  - app/database.py
  - app/main.py
  - app/models/track.py
  - app/services/event_handlers.py
  - app/services/plex_client.py
  - app/services/song_key.py
  - app/services/suggestions_discovery.py
  - app/services/suggestions_service.py
  - app/services/sync_service.py
  - app/services/vibe_service.py
findings:
  critical: 1
  warning: 5
  info: 4
  total: 10
status: issues_found
---

# Phase 10: Code Review Report

**Reviewed:** 2026-12-22T21:55:03Z
**Depth:** standard
**Files Reviewed:** 10
**Status:** issues_found

## Narrative Findings (AI reviewer)

## Summary

I reviewed the Phase 10 diff (`706f1b1..HEAD`) and the code that calls into it: the new Plex signal columns, the within-artist rank recompute, the song-key module, the rated-song, duplicate and skip filters in SQL refill and weekly discovery, rated-song eviction on rating, and the one-shot dedupe migration.

Most of the filtering logic is correct. NULL handling on `rating_count` and `skip_count` holds everywhere: the `skip_count IS NOT NULL` guard plus `COALESCE(view_count, 0)` means a NULL never causes an exclusion. Song-key normalization is consistent across vibe, refill and discovery. The migration follows the MigrationLog gate pattern correctly.

The main problem is the queue-stall risk, which this product treats as critical. Phase 10 removes the rated-TrackVibe fallback. The "bounded second pass" that replaces it does not do what its comment says in the most common case (a deficit of 1 after a single play). A vibe that was allocated zero picks is never fetched, so it cannot donate picks. The result is a queue that stays short.

## Critical Issues

### CR-01: The second pass cannot fill from vibes that got zero picks, so single-play refills can return nothing

**File:** `app/services/suggestions_service.py:1393-1449`
**Issue:** `filtered_pools` only gets an entry for a vibe when that vibe's allocation is above 0 (`if n_picks <= 0: continue` comes before the pool fetch). The second pass then loops over `filtered_pools` only. The comment says "An empty vibe's share is instead refilled from the other vibes' pools", but that only holds for vibes that already got a share.

The common steady-state trigger is one Suggestions play, which leaves a deficit of 1. Largest-remainder rounding then gives that single slot to the vibe with the largest share every time, because it has the largest fractional part. If that vibe yields no picks, the second pass has nothing else to draw from and the refill writes 0 picks. Reasons it can yield nothing:
- its centroid is NULL, so `_read_top_n_unrated_for_vibe_sync` returns `[]`
- its unrated tracks are not yet analyzed by Essentia
- all of its candidates are rated, deduped or in history

The queue then sits below 40, and it keeps shrinking until the deficit is large enough to give a share to a vibe that can produce picks. Before Phase 10, the 260517-vyq rated fallback covered this case. That fallback is now gone (D-08), so this second pass is the only remaining protection against the stall, and it does not fire in the case that matters most.
**Fix:** In the second pass, fetch pools for every active vibe, including those allocated zero picks, and cache them:
```python
if len(picks) < deficit:
    remaining = deficit - len(picks)
    weight_by_vid = dict(weights)
    for vid in sorted(weight_by_vid, key=lambda v: weight_by_vid[v], reverse=True):
        if remaining <= 0:
            break
        if vid not in filtered_pools:
            raw_pool = await asyncio.to_thread(
                _read_top_n_unrated_for_vibe_sync, vid, TOP_N_PER_VIBE,
            )
            filtered_pools[vid] = [
                p for p in raw_pool
                if song_key(p.get("artist"), p.get("title")) not in rated_keys
            ]
        pool = [p for p in filtered_pools[vid] if p["track_id"] not in chosen_ids]
        ...
```
Add a regression test: 3 vibes, with the largest-share vibe having a NULL centroid and a deficit of 1. Assert that `picks_made == 1`.

## Warnings

### WR-01: With the rated fallback removed, an unanalyzed library drains the queue to zero

**File:** `app/services/suggestions_service.py:1369-1380` (removed 260517-vyq fallback)
**Issue:** `_read_top_n_unrated_for_vibe_sync` requires all four of `energy`, `tempo`, `danceability` and `valence` to be non-NULL. The fallback existed because unrated tracks on the NAS were not Essentia-analyzed. If that is still partly true, every vibe's pool is empty. Even with CR-01 fixed, the refill then writes 0 picks on every play and the queue drains to empty. The only signal is a WARNING log line. D-08 removed the fallback on purpose, but nothing replaced it as a backstop. Under the "stalled queue is critical" rule, that gap is a ship risk.
**Fix:** Before deploying, confirm that unrated tracks on the NAS have non-NULL audio features. In code, add a last-resort pool for when every vibe pool is empty: unrated tracks with NULL features, ordered by `last_viewed_at`, still passing the rated, duplicate and skip filters. Also surface "refill produced 0 picks with deficit > 0" in `/debug/suggestions` and on the home status chip, not only in the logs.

### WR-02: `_map_track` runs on the event loop, and the new attributes trigger blocking PlexAPI reloads

**File:** `app/services/plex_client.py:39-42, 62`
**Issue:** `get_library_tracks` returns `[_map_track(t) for t in tracks]` outside `asyncio.to_thread`. PlexAPI's `PlexPartialObject.__getattribute__` (`plexapi/base.py:615-633`) calls `self._reload()` whenever an attribute is `None` on a non-full object, and that reload is a synchronous HTTP GET. Plex leaves out `skipCount` for tracks that were never skipped, and `ratingCount` for tracks with no Last.fm data.

Rated and played tracks with all other fields set used to avoid a reload. Now they reload because of `skipCount` alone. Each reload is a blocking Plex request on the event loop, once per track per full sync. This breaks Convention #1 (D-09), stalls webhook handling during sync, and makes sync slower.
**Fix:** Do the mapping in the worker thread, and read the raw XML attributes so no reload is triggered:
```python
tracks = await asyncio.to_thread(
    lambda: [_map_track(t) for t in section.searchTracks(
        container_start=container_start, container_size=container_size)]
)
# in _map_track, for the optional signals:
attrib = getattr(t, "_data", None)
attrib = attrib.attrib if attrib is not None else {}
"rating_count": utils.cast(int, attrib.get("ratingCount")),
"skip_count": utils.cast(int, attrib.get("skipCount")),
```
Apply the same treatment to `get_tracks_since` (line 81).

### WR-03: The dedupe migration shortens the queue but does not refill it, and it calls Plex during startup

**File:** `app/services/suggestions_service.py:2011-2062`, `app/main.py:295`
**Issue:**
- **No refill.** The migration deletes rated-song rows and duplicates, possibly a large share of a carry-over queue, but by design it does not refill. The queue stays short until the next play event. On the NAS, if the user does not play anything from Suggestions, the Plex playlist stays short indefinitely. The weekly tick only adds 4-9 picks.
- **Blocking startup.** `_push_removals_to_suggestions_plex` builds a `PlexServer(timeout=30)` and fetches the playlist twice, all during `lifespan`. If Plex is unreachable at container start (common when the NAS stack comes up together), startup is blocked for up to about 60-90 seconds.
- **Unguarded marker write.** The in-flight `_upsert_migration_log_sync` call is outside the `try`, so a DB lock error there aborts app startup.
**Fix:**
- After `start_scheduler()`, schedule a one-off `maybe_schedule_refill()` (for example, an APScheduler `date` job a few seconds out) when the migration removed any rows.
- Move the Plex push into that deferred job as well.
- Wrap the in-flight marker write in the same `try`.

### WR-04: Weekly discovery does not re-check song filters at write time

**File:** `app/services/suggestions_discovery.py:447-475` and `1005-1045`
**Issue:** The rated-song and mirror-song filters run when the candidate pool is read. The LLM call that follows takes seconds. During that time the event dispatcher keeps running on the same loop, so a rating event or a play-triggered `refill_mirror_sql` can happen. That can rate one of the candidate songs or queue another copy of it. `_write_discovery_picks_sync` only uses `INSERT OR IGNORE` on `track_id`, so the same song from a different album, or a song rated in the meantime, still gets queued. This breaks the SUGG-15 and SUGG-16 rules.
**Fix:** Just before `_evict_oldest_mirror_rows_sync`, reload `read_rated_song_keys_sync()` and `read_mirror_song_keys_sync()` in a thread, and drop any `valid_picks` whose song key is in either set.

### WR-05: The rank recompute rewrites every ranked row on each sync while holding the write lock

**File:** `app/services/sync_service.py:157-174`
**Issue:** `executemany("UPDATE track SET artist_popularity_rank = ? WHERE id = ?", rows)` writes every track that has a `rating_count`, about 10k rows on this library, in one transaction after every full sync, even when no rank changed. Webhook writers, such as `_update_track_rating_sync` and the mirror drain, wait on `busy_timeout` the whole time. That adds avoidable lock contention on the NAS's slower disks.
**Fix:** Only write rows whose rank actually changed:
```sql
UPDATE track SET artist_popularity_rank = ?
WHERE id = ? AND artist_popularity_rank IS NOT ?
```
Pass `(rnk, id, rnk)` as the parameters. Alternatively, select the current rank in the window query and filter in Python before the `executemany`.

## Info

### IN-01: The popularity rank counts duplicate copies of a song

**File:** `app/services/sync_service.py:159-163`
**Issue:** `ROW_NUMBER()` partitions by artist only. A hit that appears on the studio album and two compilations takes ranks 1, 2 and 3, which pushes the artist's real number-two song down to rank 4. Also, every track with an empty artist ends up in one `""` partition. Nothing reads `artist_popularity_rank` yet, so fix this before Phase 11 starts using it.
**Fix:** Rank distinct `song_key`s within each artist (for example with `DENSE_RANK` over `MAX(rating_count)` per song), and leave the rank NULL when the artist is empty.

### IN-02: Artist normalization is duplicated in three places

**File:** `app/services/sync_service.py:127-135`, `app/services/suggestions_service.py:1092-1094`, `app/services/song_key.py:28-30`
**Issue:** `_composer_artist_key` is a copy of `_artist_key`, with a "MUST stay identical" comment. `song_key.py` was written so that it has no service imports, which means it can safely own this helper.
**Fix:** Add `artist_key()` to `song_key.py` and import it in both services.

### IN-03: The skip-exclusion count in the logs is library-wide, not per pool

**File:** `app/services/suggestions_service.py:1068-1089`, `1450-1455`; `app/services/suggestions_discovery.py:466-474`
**Issue:** `skip excluded=%d` counts every unrated, skip-heavy track in the library, including ones the vibe or recency filters would have dropped anyway. It sits next to per-pool counts in the same log line, which makes it misleading when debugging a short queue. It also adds an extra full-table query to every refill.
**Fix:** Either compute the per-pool count, or rename the log label to `skip_heavy_library_total`.

### IN-04: Ratings written by the backfill path never evict queued copies

**File:** `app/services/backfill_service.py:114` (caller context)
**Issue:** `remove_rated_song_from_queue` runs only from `RatingChangedEvent`. Ratings written directly by `backfill_service` leave the matching queue rows in place. The refill filter stops new copies, but the existing ones stay until they are played or expire. The impact is low because backfill is a one-time job.
**Fix:** After backfill finishes, run `_delete_mirror_song_violations_sync`, or accept this and document it.

---

_Reviewed: 2026-12-22T21:55:03Z_
_Reviewer: Claude (gsd-code-reviewer)_
_Depth: standard_
