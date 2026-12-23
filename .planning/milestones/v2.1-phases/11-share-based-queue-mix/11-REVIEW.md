---
phase: 11-share-based-queue-mix
reviewed: 2026-12-22T00:00:00Z
depth: standard
files_reviewed: 6
files_reviewed_list:
  - app/models/suggestions.py
  - app/database.py
  - app/services/suggestions_service.py
  - app/services/suggestions_discovery.py
  - app/routers/pages.py
  - app/templates/pages/debug_suggestions.html
findings:
  critical: 3
  warning: 4
  info: 4
  total: 11
status: issues_found
---

# Phase 11: Code Review Report

**Reviewed:** 2026-12-22
**Depth:** standard (Phase 11 diff `bd72b7c..HEAD` plus immediate callers: `event_handlers.handle_rating_changed`, `api_webhooks`, `suggestions_discovery.discovery_call_weekly`, `expire_and_refresh_suggestions`, `select_diverse_picks`)
**Files Reviewed:** 6
**Status:** issues_found

## Summary

Most of the share mechanics are sound. `share_targets` always adds up to the target and never goes negative for any target from 1 to 40. `allocate_share_slots` clamps wants at 0 and sends any deficit beyond the total want to vibe_fit. All pool SQL uses bound parameters. The rediscovery exemption in `_read_mirror_rows_with_song_sync` covers both the rating hook and the Phase 10 one-shot. The debug template escapes everything that comes from tracks.

There are three blockers:

1. **Wrong rediscovery picks.** The rediscovery reader compares `last_viewed_at` as text. Webhook plays store that value as an epoch-seconds string, so tracks the user played recently look like the oldest-played tracks and get picked first.
2. **Shares can starve each other.** A share whose pool is empty sends its shortfall straight to vibe_fit, even when another special share still has room. For example, an empty new_arrival pool permanently blocks rediscovery refills on play.
3. **Queue left short when candidates exist.** If no vibe is active, or the vibe-fit pools run out, nothing else fills the gap. The queue drains toward 16 or fewer rows while the popular and new-arrival pools still have candidates.

## Critical Issues

### CR-01: Rediscovery treats recently played tracks as "not played in 6 months" (epoch vs ISO text comparison)

**File:** `app/services/suggestions_service.py:1268-1290` (`_read_rediscovery_pool_sync`). The bad data comes from `app/routers/api_webhooks.py:119,153` and `app/services/event_handlers.py:150`.
**Issue:** The webhook scrobble and partial-play paths store `last_viewed_at=str(metadata.get("lastViewedAt") or received_at)`. Plex webhook `Metadata.lastViewedAt` is an epoch-seconds integer, so the column ends up holding values like `"1766400000"`. Full sync never overwrites `last_viewed_at` (`sync_service.py:55-75`), so these values stay. The poll path writes ISO strings instead, so the column holds two formats.

The new pool filters with `t.last_viewed_at < :played_cutoff`, where the cutoff is ISO (`"2026-06-25T..."`). As text, `"1766..." < "2026-..."` is always true, so every webhook-played rated track passes the "6+ months unplayed" test. `ORDER BY t.last_viewed_at ASC` then puts all the `"17..."` strings ahead of every ISO date. The 100-row sample therefore starts with the user's most recently played favorites. The only thing that keeps them out is the 30-day `SuggestionHistory` window.

The result is the opposite of D-07: the share surfaces songs the user just played. The rationale also renders as `last played 1766400000`, because `_date_part` takes the first 10 characters of the epoch string.
**Fix:** Normalize at the point of write and repair the existing rows:
```python
# api_webhooks.py (both media.scrobble and media.stop branches)
lv = metadata.get("lastViewedAt")
if isinstance(lv, (int, float)) or (isinstance(lv, str) and lv.isdigit()):
    last_viewed = datetime.fromtimestamp(int(lv), tz=timezone.utc).isoformat()
else:
    last_viewed = lv or received_at
```
Add a one-shot MigrationLog-gated fixup:
`UPDATE track SET last_viewed_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', CAST(last_viewed_at AS INTEGER), 'unixepoch') WHERE last_viewed_at GLOB '[0-9]*' AND last_viewed_at NOT LIKE '____-%'`.
As a stopgap, the rediscovery reader could filter `AND t.last_viewed_at LIKE '____-__-__%'` (and handle NULL separately) until the data is normalized. The soft-negative sweep's `t.last_viewed_at <= sh.surfaced_at` (L2024) has the same bug.

### CR-02: Special-share shortfall skips other under-target shares, so one empty pool starves the rest

**File:** `app/services/suggestions_service.py:1131-1158` (`allocate_share_slots`) and `1764-1797` (refill loop).
**Issue:** Allocation runs once, largest want first, with ties broken in the order popular, new_arrival, rediscovery. Any shortfall goes only to vibe_fit (`overflow += alloc - len(chosen)`). Most on-play refills have a deficit of 1, so the one slot always goes to the share with the largest want, whether or not its pool can supply a track. Two realistic cases:
- **new_arrival pool empty** (no adds in 30 days, which is common): new_arrival's want stays at 4. When rediscovery also drops to want 4 it loses the tie, and when popular drops to want 4 it wins the tie but is then refilled one track at a time. Every play refill gives the slot to new_arrival, which yields 0 and overflows to vibe_fit. Rediscovery can drain to 0 and only recover when a refill has a deficit of 5 or more, such as the weekly expiry.
- **popular pool empty or thin:** `artist_popularity_rank` is NULL until a full sync has run with `rating_count`, and the top 3 songs per artist are often already rated. Popular's want then sits at 8 and wins every deficit-1 refill. new_arrival and rediscovery (want 4 or less) never refill on plays.

Queue length is unaffected, but the mix that SUGG-21..24 require is not maintained, and the rediscovery share effectively disappears between weekly ticks.
**Fix:** Before overflowing to vibe_fit, offer the shortfall to the next special share that still has want, and skip shares whose pool already came back empty:
```python
pending = dict(share_alloc)  # specials only
wants = {s: max(0, targets[s] - current_counts.get(s, 0)) for s in SPECIAL_SHARE_PRIORITY}
order = sorted(SPECIAL_SHARE_PRIORITY, key=lambda n: (-wants[n], SPECIAL_SHARE_PRIORITY.index(n)))
carry = 0
for share in order:
    ask = min(wants[share], pending.get(share, 0) + carry)
    if ask <= 0:
        continue
    chosen = ...pick(share, ask)...
    carry = (pending.get(share, 0) + carry) - len(chosen)
overflow = carry
```
Or make `allocate_share_slots` take a set of exhausted shares and call it again after each empty pool. Add a unit test: new_arrival pool empty, rediscovery want 4, deficit 1, expect 1 rediscovery pick.

### CR-03: Queue stays short when vibe-fit can't absorb overflow, even though popular/new_arrival candidates exist

**File:** `app/services/suggestions_service.py:1723-1738` (early return on `not weights`) and `1799-1816` (vibe-fit as the only overflow target).
**Issue:** Two paths leave the queue below 40 while other candidates are available:
1. `if not weights:` returns before any special share runs. Popular, new_arrival and rediscovery need no vibes or audio features (D-06..D-08), so with no active vibes nothing is filled, even though those pools have tracks.
2. Vibe-fit is the only place overflow can go. Vibe-fit needs audio features (the Phase 10 WR-01 carry-forward, and the CLAUDE.md fallback mode where audio features are unavailable). Once it can't supply tracks, the warning logs `only X/Y picks`. After that, each play of a vibe_fit row gives deficit 1, the specials are full, the slot goes to vibe_fit, and 0 picks come back. The queue shrinks toward the 16 special slots, while popular and new_arrival may still hold hundreds of candidates. Per the project rule that a stalled queue is critical, this is the Phase 11 version of the stall.
**Fix:** Move the special shares above the `weights` check, so the no-vibes path still runs them, and skip only `_pick_vibe_fit` when `weights` is empty. Then add a last backfill pass that tops up from the unrated special pools beyond their target when vibe-fit falls short. Rediscovery should stay excluded from this pass to keep the 10% hard ceiling.
```python
shortfall = deficit - len(picks)
if shortfall > 0:
    for share in ("popular", "new_arrival"):   # never rediscovery (hard cap)
        pool = [p for p in cached_pools[share] if p["track_id"] not in chosen_ids]
        extra = select_diverse_picks(pool, shortfall, artist_counts,
                                     cooldown_artists, song_keys_taken=song_keys_taken)
        ...
        shortfall -= len(extra)
        if shortfall <= 0:
            break
```
Log the backfill amount in the `refill shares:` line.

## Warnings

### WR-01: Weekly LLM discovery evicts the oldest rows regardless of source, and the deficit gate then never rebalances

**File:** `app/services/suggestions_discovery.py:1025-1036`, with `_evict_oldest_mirror_rows_sync` at `app/services/suggestions_service.py:255-316`.
**Issue:** The weekly tick runs expire, then `refill_mirror_sql` (which leaves a balanced mix), then discovery. Discovery evicts `current + len(picks) - 40` of the oldest rows, which can be popular, rediscovery or new_arrival rows, and inserts `discovery` rows that count toward vibe_fit. The queue is back at 40, so the deficit gate is 0 and allocation does not run again until plays happen. Every week the specials fall below target and vibe_fit goes over. CR-02 can then stop them from recovering.
**Fix:** In the discovery eviction, evict from the over-target share first, which is vibe_fit including discovery rows: `ORDER BY CASE WHEN COALESCE(source,'vibe_fit') IN ('vibe_fit','discovery') THEN 0 ELSE 1 END, added_at, id`. Alternatively, run discovery before the expire-and-refill step.

### WR-02: Concurrent refills can break the rediscovery hard ceiling (and overshoot 40)

**File:** `app/services/suggestions_service.py:1741-1743`, `1762-1797`.
**Issue:** `_count_mirror_rows_sync`, `_read_mirror_source_counts_sync`, the pool reads and `_write_sql_refill_results_sync` each run in their own transaction, and nothing serializes `refill_mirror_sql`. It can run at the same time from the event dispatcher (play drain or rating hook), from the scheduler (weekly expiry) and from `api_vibes.py:1094`, which uses an unawaited `asyncio.create_task`. Two overlapping refills both read rediscovery at 3/4, both allocate 1, and both insert different tracks. That leaves 5 rediscovery rows, which breaks D-03's "cap at 10%", and the queue goes over 40. Phase 11 adds a new invariant on top of this existing race.
**Fix:** Serialize refills with a module-level `asyncio.Lock`:
```python
_refill_lock = asyncio.Lock()
async def refill_mirror_sql(...):
    async with _refill_lock:
        ... existing body ...
```
All callers are on the same event loop, so this is enough.

### WR-03: `api_vibes` refill with `target=15` uses rescaled share targets

**File:** `app/routers/api_vibes.py:1094` combined with `share_targets(target)` / `allocate_share_slots(..., target)` (`suggestions_service.py:1101-1158`).
**Issue:** `share_targets(15)` gives popular 3, rediscovery 2 (`round(1.5)` is 2 with banker's rounding), new_arrival 2 and vibe_fit 8. The current per-share counts are still measured against the 40-track queue. When the queue is below 15 (bootstrap or recovery), the per-vibe CTA fills by the 15-track ratios, while the next play refill measures against 40. The two refills disagree about what each share wants, and the debug page always shows targets for 40.
**Fix:** Always compute share targets from `SUGGESTIONS_TARGET_SIZE`, and let `target` gate only the deficit: `share_alloc = allocate_share_slots(deficit, current_counts)` with the default target. Alternatively, drop the `target=15` override in `api_vibes`.

### WR-04: Picks dropped by `INSERT OR IGNORE` are still pushed to Plex and counted toward share actuals

**File:** `app/services/suggestions_service.py:1545-1563`, `1842-1856`.
**Issue:** The write helper silently ignores a pick whose `track_id` is already in the mirror, which can happen in the WR-02 race. The pick is still in `picks`, so it is pushed to Plex, counted in `actual[...]`, counted in `picks_made`, and written to `SuggestionHistory`. The Plex playlist and the mirror then disagree until the weekly prune, and the `refill shares:` log overstates the result.
**Fix:** Check `result.rowcount` for each insert in `_write_sql_refill_results_sync`, return the inserted picks, and use that list for the Plex push and the counts.

## Info

### IN-01: Popular pool can't reach ranks 2-3 in large libraries
**File:** `app/services/suggestions_service.py:1236-1240`.
**Issue:** `ORDER BY artist_popularity_rank ASC, RANDOM() LIMIT 400` fills all 400 rows with rank-1 tracks when there are more than 400 unrated rank-1 candidates. `select_diverse_picks` also gives more weight to earlier list positions.
**Fix:** Sample per rank, for example `ORDER BY RANDOM() * artist_popularity_rank`, or use a weighted key such as `ORDER BY artist_popularity_rank + (RANDOM() % 1000) / 1000.0`.

### IN-02: Rediscovery never reaches never-played rated tracks once 100 or more old-played tracks exist
**File:** `app/services/suggestions_service.py:1283-1286`.
**Issue:** The sort puts NULLs last and the reader takes `LIMIT 100`, so never-played 5-star tracks are never sampled in a mature library. This follows D-07 to the letter, but it may not be the intent.
**Fix:** Reserve a few sample slots for `last_viewed_at IS NULL`, or `UNION` a small random NULL sample.

### IN-03: `NOT IN (hard_artist)` excludes every NULL-artist track once any pending hard_artist exists
**File:** `app/services/suggestions_service.py:1168-1173` (`_SHARE_POOL_EXCLUSIONS_SQL`, copied from the vibe reader).
**Issue:** `NULL NOT IN (non-empty set)` evaluates to NULL, so tracks with no artist drop out of all three new pools whenever any hard_artist signal is pending. This is the existing pattern, now copied into three more readers.
**Fix:** `AND (t.artist IS NULL OR t.artist NOT IN (...))`.

### IN-04: Debug queue mix counts rows the queue list hides
**File:** `app/routers/pages.py:428-437`.
**Issue:** The mix counts every mirror row, including rows whose `Track` no longer exists, but the "Current queue (N / 40)" header counts only rows that resolve to a track. The two numbers can disagree with no explanation. This is intentional per the code comment, but the page doesn't say so.
**Fix:** Show the orphan count, for example `orphans: {{ rows|length - queue|length }}`, next to the mix.

---

_Reviewed: 2026-12-22_
_Reviewer: Claude (gsd-code-reviewer)_
_Depth: standard_
