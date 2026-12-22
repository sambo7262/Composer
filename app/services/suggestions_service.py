"""Phase 7 (Plan 01) — Suggestions queue service.

Module-level singleton + state pattern (Phase 5 D-08, mirrors
sync_service.py / analysis_service.py / vibe_service.py).

Public API:
  - bootstrap_suggestions_queue() — register the Composer · Suggestions
    ManagedPlaylist row. Idempotent: if the row already exists, returns
    silently. The Plex playlist itself is materialized on first non-empty
    refill (because PlexAPI rejects createPlaylist calls with an empty
    items list). Bootstrap registers a ManagedPlaylist row with
    ``plex_rating_key=""`` sentinel; refill detects the sentinel and calls
    :func:`_materialize_suggestions_plex_playlist` to create the Plex
    playlist and update the row (CR-01).
  - drain_track_from_mirror(rating_key) — remove the track from
    SuggestionsMirror IF it is currently a member. Returns True if removed.
  - maybe_schedule_refill(target=30) — Phase 7.1 SUGG-12: if mirror size <
    target, directly await :func:`refill_mirror_sql` (free SQL hot path —
    no LLM, no cost breaker). Returns the deficit (target - current_size);
    0 means no refill needed. Symbol name preserved for monkeypatch
    stability in test_event_handlers.py.
  - refill_mirror_sql(target=30) — Phase 7.1 SUGG-12: SQL-driven refill.
    Surfaces UNRATED tracks ordered by z-score-normalized distance to
    the per-vibe centroid (via :func:`_read_top_n_unrated_for_vibe_sync`).
    Rated tracks already live in their vibe playlists; Suggestions is the
    discovery surface for unrated/unlistened content. Free, instant, zero
    LLM tokens consumed on every play. Replaces the deleted Phase 7
    LLM-ranking refill.
  - run_phase_07_suggestions_bootstrap() — lifespan migration entry point;
    gated by MigrationLog(phase_id='7.0-suggestions-bootstrap').
  - get_state() — return the module-level SuggestionsServiceStatus dataclass.

Phase 7.1 (D-D1) DELETED the entire legacy LLM-ranking section: the
whole-queue and per-vibe Anthropic-call entry points, the 8000-token
ranking constant introduced by 260514-e6w, the LLM ranking pydantic
shapes, the audio-feature shortlist builder, the system / user prompt
builders, the per-vibe distance helper, the soft-negative reader, the
LLM cost-breaker integration, and the Composer context blurb. Callers
in ``app/routers/api_vibes.py`` were retargeted to ``refill_mirror_sql``
directly. See
``.planning/phases/07.1-suggestions-cost-architecture-sql-refill-weekly-discovery/07.1-CONTEXT.md``
D-D1 for the full deletion list and rationale.

ALL PlexAPI work (when Plan 02 wires it in) routes through
``plex_playlist_service`` (which itself wraps in ``asyncio.to_thread`` per
Phase 5 D-09). The static AST test in
``tests/test_suggestions_service.py::TestSuggestionsServiceAstShape`` asserts
that every ``Session(get_engine())`` block in this module lives inside a
``_*_sync`` helper.
"""
from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
from pydantic import BaseModel
from sqlalchemy import text
from sqlmodel import Session, select

from app.database import get_engine
from app.models.vibe import ManagedPlaylist, MigrationLog
from app.services.plex_playlist_service import update_playlist_items
from app.services.song_key import (
    read_mirror_song_keys_sync,
    read_rated_song_keys_sync,
    song_key,
)

logger = logging.getLogger(__name__)

# Z-score normalization clamp — mirrors vibe_service._STD_FLOOR so the
# unrated SQL refill computes distance in the same numeric space as
# vibe_service._slot_track_inner.
_STD_FLOOR = 1e-6

SUGGESTIONS_TARGET_SIZE = 40  # v2.1 SUGG-20 (was 30)
# SUGG-19 / D-12: exclude unrated tracks with skip_count >= this AND
# skip_count >= view_count; NULL skip_count never excludes.
SUGGESTIONS_SKIP_MIN = 2
SUGGESTIONS_PLAYLIST_NAME = "Composer · Suggestions"  # Phase 6 D-25 namespace
PHASE_07_MIGRATION_ID = "7.0-suggestions-bootstrap"
# QUICK FIX (260517-p2b) — Phase 8.3 one-shot lifespan trim of pre-existing
# oversized SuggestionsMirror down to SUGGESTIONS_TARGET_SIZE. The 260517-nkt
# discovery WRITE cap is forward-looking only; this migration cleans the
# carryover state once so maybe_schedule_refill's deficit gate can re-open
# and the rate-feedback loop unstalls. Gated by MigrationLog(phase_id=...).
PHASE_08_3_MIGRATION_ID = "8.3-trim-suggestions-mirror-to-target"
# Phase 10 SUGG-18 / D-11 — one-shot lifespan cleanup of carry-over queue
# rows whose song is rated anywhere, plus duplicate song copies (keeps the
# oldest). Gated by MigrationLog(phase_id=...).
PHASE_10_SONG_DEDUPE_MIGRATION_ID = "10-suggestions-song-dedupe"
# Sentinel for "Plex playlist not yet created" — Plan 02 first refill detects
# this and runs the real plex_playlist_service.create_playlist call with the
# first batch of suggestions.
DEFERRED_PLEX_RATING_KEY_SENTINEL = ""

# Phase 7.1 SUGG-12 / D-B2 — top-N closest-to-centroid TrackVibe rows per
# vibe; the SQL ranking pool for refill_mirror_sql. Light randomization
# within this pool gives variety without destroying taste-fit. Tunable
# post-deploy.
TOP_N_PER_VIBE = 400  # 261128-ee3: was 100 — too narrow, same tracks recycled

# 261128-ee3 freshness knobs.
SUGGESTIONS_TRACK_REPEAT_DAYS = 30   # a track can't resurface for 30d (was 14)
SUGGESTIONS_ARTIST_COOLDOWN_DAYS = 7  # prefer artists not surfaced this week
SUGGESTIONS_MAX_PER_ARTIST = 2       # cap per artist across the whole queue
SUGGESTIONS_MAX_AGE_DAYS = 14        # weekly tick expires unplayed picks this old

# Phase 11 (SUGG-21..24) — share-based queue mix. Each special share targets
# round(share * SUGGESTIONS_TARGET_SIZE) slots; vibe_fit is the remainder.
SUGGESTIONS_SHARE_POPULAR = 0.20
SUGGESTIONS_SHARE_REDISCOVERY = 0.10  # hard ceiling — user: "cap at 10%"
SUGGESTIONS_SHARE_NEW_ARRIVAL = 0.10
SUGGESTIONS_POPULAR_MAX_RANK = 3       # each artist's top-3 best-known songs
SUGGESTIONS_REDISCOVERY_MIN_DAYS = 180  # rated + unplayed for 6+ months
SUGGESTIONS_REDISCOVERY_SAMPLE = 100   # oldest-played sample for variety
SUGGESTIONS_NEW_ARRIVAL_DAYS = 30
SUGGESTIONS_SHARE_POOL_LIMIT = 400
SHARE_SOURCES = ("vibe_fit", "popular", "rediscovery", "new_arrival")
SPECIAL_SHARE_PRIORITY = ("popular", "new_arrival", "rediscovery")  # D-04 ties
_SPECIAL_SHARE_FRACTIONS = {
    "popular": SUGGESTIONS_SHARE_POPULAR,
    "rediscovery": SUGGESTIONS_SHARE_REDISCOVERY,
    "new_arrival": SUGGESTIONS_SHARE_NEW_ARRIVAL,
}


@dataclass
class SuggestionsServiceStatus:
    state: str = "idle"  # "idle" | "bootstrapping" | "refilling" | "error"
    last_bootstrap_at: Optional[str] = None
    last_drain_at: Optional[str] = None
    last_error: Optional[str] = None


_status: SuggestionsServiceStatus = SuggestionsServiceStatus()


def get_state() -> SuggestionsServiceStatus:
    return _status


# ------------------------------------------------------------------
# Sync DB helpers — every Session(get_engine()) lives in a _*_sync
# function called via asyncio.to_thread (Phase 5 D-09).
# ------------------------------------------------------------------


def _find_suggestions_managed_playlist_sync() -> Optional[ManagedPlaylist]:
    with Session(get_engine()) as session:
        stmt = select(ManagedPlaylist).where(
            ManagedPlaylist.kind == "suggestions"
        )
        return session.exec(stmt).first()


def _insert_managed_playlist_sync(plex_rating_key: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with Session(get_engine()) as session:
        session.add(
            ManagedPlaylist(
                kind="suggestions",
                vibe_id=None,
                plex_rating_key=plex_rating_key,
                composer_name=SUGGESTIONS_PLAYLIST_NAME,
                last_pushed_at=now,
                track_count=0,
            )
        )
        session.commit()


def _delete_mirror_row_sync(rating_key: str) -> bool:
    """Delete SuggestionsMirror row WHERE track.plex_rating_key matches.
    Returns True if a row was deleted, False if no membership.
    """
    with Session(get_engine()) as session:
        result = session.execute(
            text(
                """
                DELETE FROM suggestionsmirror
                WHERE track_id = (
                    SELECT id FROM track WHERE plex_rating_key = :rk
                )
                """
            ),
            {"rk": rating_key},
        )
        session.commit()
        return (result.rowcount or 0) > 0


def _count_mirror_rows_sync() -> int:
    with Session(get_engine()) as session:
        return (
            session.execute(
                text("SELECT COUNT(*) FROM suggestionsmirror")
            ).scalar()
            or 0
        )


def _read_all_mirror_rating_keys_sync() -> list[str]:
    """Return every SuggestionsMirror row's Track.plex_rating_key, ordered
    by ``sm.added_at ASC, sm.id ASC`` (oldest-first).

    Used by ``discovery_call_weekly``'s NotFound self-heal branch
    (260517-nkt): when Plex returns NotFound on the update_playlist_items
    push, the playlist was deleted user-side and we must re-materialize
    from the FULL current mirror (post-write, post-evict), not just the
    new picks. Mirrors the data shape consumed by
    ``_materialize_suggestions_plex_playlist``.
    """
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                """
                SELECT t.plex_rating_key
                FROM suggestionsmirror sm
                JOIN track t ON t.id = sm.track_id
                ORDER BY sm.added_at ASC, sm.id ASC
                """
            )
        ).all()
        return [str(r[0]) for r in rows if r[0] is not None]


def _read_plex_keys_for_track_ids_sync(track_ids: list[int]) -> list[str]:
    """Return Track.plex_rating_key values for the given track ids,
    preserving the input order.

    Used by ``discovery_call_weekly`` to derive the rating keys to push
    to Plex from the LLM-returned ``DiscoveryPick`` objects (which carry
    ``track_id`` only). Missing track ids (or NULL plex_rating_key) are
    skipped silently — caller can detect via length comparison if needed.
    """
    if not track_ids:
        return []
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                "SELECT id, plex_rating_key FROM track "
                "WHERE id IN (" + ",".join(str(int(i)) for i in track_ids) + ")"
            )
        ).all()
        by_id = {int(r[0]): r[1] for r in rows if r[1] is not None}
        return [str(by_id[int(tid)]) for tid in track_ids if int(tid) in by_id]


def _evict_oldest_mirror_rows_sync(evict_count: int) -> list[str]:
    """Evict the oldest ``evict_count`` rows from SuggestionsMirror; return
    the corresponding Track.plex_rating_key values oldest-first so the
    caller can remove them from the Plex playlist symmetrically.

    Ordering: ``ORDER BY sm.added_at ASC, sm.id ASC``. ``added_at`` is an
    ISO 8601 UTC string (model line 43), and every writer in this codebase
    uses ``datetime.now(timezone.utc).isoformat()`` so lexicographic
    comparison is correct — DO NOT cast to datetime. The ``sm.id ASC``
    tiebreaker keeps eviction deterministic when two rows share the same
    timestamp (e.g. a discovery batch that writes within the same second).

    Concurrency note: this helper plus ``_write_discovery_picks_sync`` run
    in two separate transactions, which is acceptable because discovery is
    the sole writer to SuggestionsMirror under the weekly cron path
    (``refill_mirror_sql`` is the other writer, but it only fires on play,
    and the weekly cron runs at a quiet hour). The UNIQUE(track_id)
    constraint at suggestions model line 41 makes any accidental collision
    a hard error rather than silent corruption.

    Caller contract: this helper is sync; ``discovery_call_weekly`` wraps
    it via ``asyncio.to_thread`` per Phase 5 Convention #1.
    """
    if evict_count <= 0:
        return []
    with Session(get_engine()) as session:
        # SELECT first to capture plex_rating_key values in the same order
        # the DELETE will use, so the returned list is deterministically
        # oldest-first.
        rows = session.execute(
            text(
                """
                SELECT t.plex_rating_key
                FROM suggestionsmirror sm
                JOIN track t ON t.id = sm.track_id
                ORDER BY sm.added_at ASC, sm.id ASC
                LIMIT :n
                """
            ),
            {"n": evict_count},
        ).all()
        evicted_keys: list[str] = [
            str(r[0]) for r in rows if r[0] is not None
        ]
        # DELETE via subquery so SQLite's ORDER BY + LIMIT semantics on
        # the DELETE itself are well-defined (raw "DELETE ... ORDER BY"
        # support varies by SQLite build).
        session.execute(
            text(
                """
                DELETE FROM suggestionsmirror
                WHERE id IN (
                    SELECT id FROM suggestionsmirror
                    ORDER BY added_at ASC, id ASC
                    LIMIT :n
                )
                """
            ),
            {"n": evict_count},
        )
        session.commit()
        return evicted_keys


def _update_suggestions_managed_playlist_rk_sync(
    new_plex_rating_key: str, track_count: int,
) -> bool:
    """CR-01 fix — replace the deferred-sentinel plex_rating_key on the
    existing ManagedPlaylist(kind='suggestions') row in-place. Used by
    the first non-empty refill to materialize the Plex playlist.

    Returns True if a row was updated, False if no suggestions row exists
    (caller should treat as a bootstrap-skipped state).
    """
    now = datetime.now(timezone.utc).isoformat()
    with Session(get_engine()) as session:
        row = session.exec(
            select(ManagedPlaylist).where(
                ManagedPlaylist.kind == "suggestions"
            )
        ).first()
        if row is None:
            return False
        row.plex_rating_key = new_plex_rating_key
        row.track_count = track_count
        row.last_pushed_at = now
        session.add(row)
        session.commit()
        return True


def _read_migration_log_sync(phase_id: str) -> Optional[MigrationLog]:
    with Session(get_engine()) as session:
        return session.exec(
            select(MigrationLog).where(MigrationLog.phase_id == phase_id)
        ).first()


def _upsert_migration_log_sync(
    phase_id: str, completed_at: Optional[str]
) -> None:
    with Session(get_engine()) as session:
        row = session.exec(
            select(MigrationLog).where(MigrationLog.phase_id == phase_id)
        ).first()
        if row is None:
            session.add(MigrationLog(phase_id=phase_id, completed_at=completed_at))
        else:
            row.completed_at = completed_at
            session.add(row)
        session.commit()


# ------------------------------------------------------------------
# Async public API
# ------------------------------------------------------------------


async def _create_plex_suggestions_playlist() -> Optional[str]:
    """Plan 01 placeholder for the Plex playlist creation step.

    Returns None to signal "deferred — first refill will create the
    playlist". This indirection exists so tests can patch the helper to
    assert it is or is not called along the idempotent paths without
    touching real Plex.

    The deferred materialization lives in
    :func:`_materialize_suggestions_plex_playlist` (CR-01 fix), called by
    both refill entry points the first time they have at least one pick
    AND the existing ManagedPlaylist row still carries the empty-string
    sentinel.
    """
    # Bootstrap path: no-op. PlexAPI rejects createPlaylist with an empty
    # items list (BadRequest), and bootstrap has no seed tracks to pass.
    # The ManagedPlaylist row gets the empty-string sentinel; the first
    # refill calls _materialize_suggestions_plex_playlist to fill it in.
    return None


def _find_existing_suggestions_playlist_sync(plex, registered_rk: str):
    """261128-ee3 — return the Plex playlist Composer should keep using, or
    None if there truly is none (only then may a new one be created).

    1. The registered ratingKey, if Plex still has it. Only a genuine
       ``NotFound`` falls through — any other error (network, auth)
       propagates so the caller does NOT create a playlist on uncertainty.
    2. Otherwise any playlist titled exactly ``SUGGESTIONS_PLAYLIST_NAME``
       (adopt it — e.g. one an earlier buggy self-heal created).
    Sync: PlexAPI calls; run via ``asyncio.to_thread``.
    """
    from plexapi.exceptions import NotFound

    if registered_rk:
        try:
            return plex.fetchItem(int(registered_rk))
        except NotFound:
            pass
    for pl in plex.playlists():
        if getattr(pl, "title", None) == SUGGESTIONS_PLAYLIST_NAME:
            return pl
    return None


def _delete_duplicate_suggestions_playlists_sync(
    plex_url: str, plex_token: str, registered_rk: str,
) -> list[str]:
    """261128-ee3 — delete extra Plex playlists titled exactly
    ``SUGGESTIONS_PLAYLIST_NAME`` that are NOT the registered one.

    Safety: does nothing unless the registered playlist is confirmed to
    exist in Plex, so the live Suggestions playlist can never be the one
    removed. Only the exact Composer-namespaced title is touched.
    Returns the deleted ratingKeys.
    """
    from plexapi.server import PlexServer

    if not plex_url or not plex_token or not registered_rk:
        return []
    plex = PlexServer(plex_url, plex_token, timeout=30)
    plex.fetchItem(int(registered_rk))  # raises if missing → no deletes
    deleted: list[str] = []
    for pl in plex.playlists():
        if (
            getattr(pl, "title", None) == SUGGESTIONS_PLAYLIST_NAME
            and str(pl.ratingKey) != str(registered_rk)
        ):
            pl.delete()
            deleted.append(str(pl.ratingKey))
    return deleted


async def delete_duplicate_suggestions_playlists() -> list[str]:
    """Async wrapper for the weekly tick. Best-effort; returns deleted keys."""
    mp = await asyncio.to_thread(_find_suggestions_managed_playlist_sync)
    if mp is None or not mp.plex_rating_key:
        return []
    plex_url, plex_token = await asyncio.to_thread(_read_plex_creds_sync)
    deleted = await asyncio.to_thread(
        _delete_duplicate_suggestions_playlists_sync,
        plex_url, plex_token, mp.plex_rating_key,
    )
    if deleted:
        logger.warning(
            "Deleted %d duplicate %r Plex playlists: %s (kept rk=%s).",
            len(deleted), SUGGESTIONS_PLAYLIST_NAME, deleted,
            mp.plex_rating_key,
        )
    return deleted


async def _materialize_suggestions_plex_playlist(
    plex_url: str, plex_token: str, seed_rating_keys: List[str],
) -> Optional[str]:
    """CR-01 fix — create the Composer · Suggestions Plex playlist on the
    first non-empty refill and update the existing ManagedPlaylist
    (kind='suggestions') row in-place with the returned ratingKey.

    Returns the new ratingKey on success, or None if the call failed (logged
    via ``logger.exception``) so the caller can continue without raising.

    Why this lives here and not in ``plex_playlist_service``:
      - ``plex_playlist_service.create_playlist`` inserts a new
        ``ManagedPlaylist(kind='vibe')`` row. Suggestions need to UPDATE
        the existing ``kind='suggestions'`` sentinel row instead — using
        the generic helper would leave us with two rows (one of the wrong
        kind) to clean up. A small inline PlexServer call keeps the row
        invariant clean.
      - Every PlexAPI call wrapped in ``asyncio.to_thread`` per
        Phase 5 D-09 / Pitfall 4.
    """
    if not plex_url or not plex_token:
        logger.info(
            "Suggestions Plex materialization skipped: Plex not configured "
            "(plex_url or plex_token empty)."
        )
        return None
    if not seed_rating_keys:
        return None  # nothing to seed; caller will retry on next refill

    from plexapi.server import PlexServer

    mp = await asyncio.to_thread(_find_suggestions_managed_playlist_sync)
    registered_rk = mp.plex_rating_key if mp is not None else ""

    def _create_sync() -> Tuple[str, int]:
        plex = PlexServer(plex_url, plex_token, timeout=30)
        key_str = ",".join(str(k) for k in seed_rating_keys)
        tracks = plex.fetchItems(f"/library/metadata/{key_str}")
        # 261128-ee3 — NEVER create a duplicate. Callers reach this on any
        # "not found"/"404" error, which used to include a single stale
        # TRACK key while the playlist itself was fine → a new
        # "Composer · Suggestions" on every such refill (NAS had 4).
        existing = _find_existing_suggestions_playlist_sync(
            plex, registered_rk,
        )
        if existing is not None:
            present = {str(i.ratingKey) for i in existing.items()}
            to_add = [t for t in tracks if str(t.ratingKey) not in present]
            if to_add:
                existing.addItems(to_add)
            logger.warning(
                "Suggestions materialize: reusing existing Plex playlist "
                "rk=%s instead of creating a duplicate (+%d tracks).",
                existing.ratingKey, len(to_add),
            )
            return str(existing.ratingKey), len(present) + len(to_add)
        if not tracks:
            raise ValueError("no seed tracks resolved in Plex")
        new_pl = plex.createPlaylist(
            title=SUGGESTIONS_PLAYLIST_NAME, items=tracks,
        )
        return str(new_pl.ratingKey), len(tracks)

    try:
        new_rk, track_count = await asyncio.to_thread(_create_sync)
    except Exception:
        logger.exception(
            "First Suggestions refill: failed to materialize Plex playlist "
            "%r — will retry on next refill.",
            SUGGESTIONS_PLAYLIST_NAME,
        )
        return None

    updated = await asyncio.to_thread(
        _update_suggestions_managed_playlist_rk_sync, new_rk, track_count,
    )
    if not updated:
        logger.warning(
            "Suggestions Plex playlist created (ratingKey=%s) but no "
            "ManagedPlaylist(kind='suggestions') row found to update — "
            "bootstrap was likely skipped. Plex playlist is orphaned.",
            new_rk,
        )
        return new_rk

    logger.info(
        "First Suggestions refill: created Plex playlist %r "
        "(ratingKey=%s, %d seed tracks); ManagedPlaylist row updated.",
        SUGGESTIONS_PLAYLIST_NAME, new_rk, track_count,
    )
    return new_rk


async def remove_tracks_from_suggestions_playlist(
    plex_url: str,
    plex_token: str,
    mp_rating_key: str,
    rating_keys_to_remove: list[str],
) -> int:
    """Remove rating keys from the Composer-managed Suggestions Plex
    playlist. Returns the playlist's item count AFTER removal.

    Counterpart to :func:`plex_playlist_service.update_playlist_items`
    (additive) so discovery's evict-then-add flow (260517-nkt) can prune
    the Plex playlist symmetrically with the SuggestionsMirror cap.

    Pre-flight :func:`plex_playlist_service.is_managed_playlist` (OPS-06
    / Pitfall 20) — raises :class:`PermissionError` if False. Returns 0
    immediately for an empty ``rating_keys_to_remove`` list (no
    PlexServer construction in that case).

    All PlexAPI calls dispatched via :func:`asyncio.to_thread` per Phase
    5 Convention #1. NotFound on the playlist is intentionally NOT caught
    — the caller (``discovery_call_weekly``) owns the self-heal path
    that re-materializes from the current mirror.
    """
    if not rating_keys_to_remove:
        return 0

    # Pre-flight: import + guard mirrors update_playlist_items:246 EXACTLY.
    from app.services.plex_playlist_service import is_managed_playlist
    if not is_managed_playlist(mp_rating_key):
        raise PermissionError(
            f"OPS-06 / Pitfall 20: playlist {mp_rating_key} is not "
            f"Composer-managed (no ManagedPlaylist row); refusing to mutate."
        )

    # GAP-03 / update_playlist_items:260 idiom — cast to int once up-front
    # so all fetchItem call sites receive int, avoiding PlexAPI's URL-concat
    # bug on bare-string ekeys.
    playlist_key_int = int(mp_rating_key)

    # Lazy import keeps the suggestions_service module-import graph free of
    # plexapi (test environments can monkeypatch plexapi.server.PlexServer
    # to a stub before this helper is invoked).
    from plexapi.server import PlexServer

    from app.services.plex_playlist_service import (
        remove_rating_keys_from_playlist_sync,
    )

    def _remove_items_sync() -> int:
        plex = PlexServer(plex_url, plex_token, timeout=30)
        playlist = plex.fetchItem(playlist_key_int)
        # 261128-ee3: remove via the playlist's own items (no per-track
        # fetchItem — a 404 on a vanished library track aborted removal).
        remove_rating_keys_from_playlist_sync(playlist, rating_keys_to_remove)
        return len(plex.fetchItem(playlist_key_int).items())

    return await asyncio.to_thread(_remove_items_sync)


async def bootstrap_suggestions_queue() -> None:
    """D-01 / D-02 — single bootstrap path called from BOTH wizard
    finalize and the Phase 7 lifespan migration.

    Steps:
    1. If a ManagedPlaylist(kind='suggestions') row already exists,
       return silently (idempotent).
    2. Otherwise attempt to create the Plex playlist (Plan 01 defers;
       returns None — see ``_create_plex_suggestions_playlist``).
    3. Register the ManagedPlaylist row. If Plex creation was deferred,
       use the empty-string sentinel; Plan 02 will update the row when
       it creates the Plex playlist on the first refill.
    """
    global _status
    existing = await asyncio.to_thread(_find_suggestions_managed_playlist_sync)
    if existing is not None:
        logger.info(
            "Suggestions bootstrap: ManagedPlaylist(kind=suggestions) already "
            "exists (plex_rating_key=%r); short-circuiting.",
            existing.plex_rating_key,
        )
        return

    _status = SuggestionsServiceStatus(
        state="bootstrapping",
        last_bootstrap_at=datetime.now(timezone.utc).isoformat(),
    )
    plex_rating_key = await _create_plex_suggestions_playlist()
    if plex_rating_key is None:
        plex_rating_key = DEFERRED_PLEX_RATING_KEY_SENTINEL
    await asyncio.to_thread(_insert_managed_playlist_sync, plex_rating_key)
    _status = SuggestionsServiceStatus(
        state="idle",
        last_bootstrap_at=datetime.now(timezone.utc).isoformat(),
    )
    if plex_rating_key == DEFERRED_PLEX_RATING_KEY_SENTINEL:
        logger.info(
            "Suggestions bootstrap (Plan 01 deferred): ManagedPlaylist row "
            "registered with sentinel plex_rating_key=''; Plan 02 first "
            "refill will create the Plex playlist '%s'.",
            SUGGESTIONS_PLAYLIST_NAME,
        )
    else:
        logger.info(
            "Suggestions bootstrap complete: Plex playlist '%s' "
            "(ratingKey=%s) registered as ManagedPlaylist(kind=suggestions).",
            SUGGESTIONS_PLAYLIST_NAME,
            plex_rating_key,
        )


async def drain_track_from_mirror(rating_key: str) -> bool:
    """SUGG-03 drain half — remove the track row if currently in the mirror.
    Returns True if a row was deleted, False if the played track was not in
    the queue (e.g. user played a track outside Suggestions; no-op).
    """
    if not rating_key:
        return False
    removed = await asyncio.to_thread(_delete_mirror_row_sync, rating_key)
    if removed:
        global _status
        _status = SuggestionsServiceStatus(
            state=_status.state,
            last_bootstrap_at=_status.last_bootstrap_at,
            last_drain_at=datetime.now(timezone.utc).isoformat(),
        )
    return removed


async def maybe_schedule_refill(
    target: int = SUGGESTIONS_TARGET_SIZE,
) -> int:
    """D-03 / Phase 7.1 SUGG-12 — threshold gate. When SuggestionsMirror.size
    < target, await :func:`refill_mirror_sql` (free SQL hot path; no LLM,
    no cost breaker check needed). Returns the deficit at gate-check time.

    Symbol name preserved for monkeypatch stability: existing tests in
    test_event_handlers.py monkeypatch this attribute by name (~6 sites).
    Renaming would force test churn for no behavioral benefit.
    """
    current = await asyncio.to_thread(_count_mirror_rows_sync)
    deficit = max(0, target - current)
    if deficit > 0:
        try:
            await refill_mirror_sql(target=target)
        except Exception:
            logger.exception(
                "refill_mirror_sql raised during maybe_schedule_refill "
                "(deficit=%d); event_handlers caller will continue.",
                deficit,
            )
    return deficit


async def run_phase_07_suggestions_bootstrap() -> None:
    """Lifespan migration gate per D-02 — fires once per Composer install.

    Mirrors ``run_phase_61_migration``: read MigrationLog row, run if absent
    OR completed_at IS NULL, persist completed_at on success. Failure
    path: log + return without setting completed_at so the next restart
    retries.
    """
    existing = await asyncio.to_thread(
        _read_migration_log_sync, PHASE_07_MIGRATION_ID
    )
    if existing is not None and existing.completed_at is not None:
        logger.info(
            "Phase 7 suggestions bootstrap migration already complete "
            "(completed_at=%s); skipping.",
            existing.completed_at,
        )
        return

    # Defensive: insert in-flight marker (completed_at=NULL) BEFORE running,
    # so a crash mid-bootstrap doesn't leave the next restart in a "no row"
    # state confused with "never run". Mirrors run_phase_61_migration.
    await asyncio.to_thread(
        _upsert_migration_log_sync, PHASE_07_MIGRATION_ID, None
    )

    try:
        await bootstrap_suggestions_queue()
    except Exception:
        logger.exception(
            "Phase 7 suggestions bootstrap migration failed; will retry "
            "on next restart (completed_at remains NULL)."
        )
        return

    await asyncio.to_thread(
        _upsert_migration_log_sync,
        PHASE_07_MIGRATION_ID,
        datetime.now(timezone.utc).isoformat(),
    )
    logger.info("Phase 7 suggestions bootstrap migration complete.")



# ============================================================================
# Phase 7.1 SUGG-12 — SQL-driven refill (replaces the deleted Phase 7
# LLM-ranking entry point). Free, instant, zero LLM tokens. See:
#   .planning/notes/phase-07-followup-cost-architecture.md (Option C)
#   .planning/phases/07.1-suggestions-cost-architecture-sql-refill-weekly-discovery/
#     07.1-CONTEXT.md (D-B1 / D-B2 / D-D1)
# ============================================================================


class RefillResult(BaseModel):
    """Phase 7.1 — outcome of one refill cycle. SQL refill always reports
    ``breaker_tripped=False`` (no LLM, no cost meter to gate).
    """

    picks_made: int = 0
    shortlist_size: int = 0
    latency_ms: int = 0
    cost_usd: float = 0.0
    breaker_tripped: bool = False


def _insert_refill_trigger_log_sync(
    event_source: str,
    candidates: int,
    picks: int,
    latency_ms: int,
    cost_usd: float,
    breaker_tripped: bool,
    target_vibe_id: Optional[int] = None,
    error: Optional[str] = None,
) -> int:
    """Append one RefillTriggerLog row and return its id. Phase 7.1: used
    by ``refill_mirror_sql`` for empty-pool / no-active-vibes paths where
    ``_write_sql_refill_results_sync`` is not invoked.
    """
    from app.models.suggestions import RefillTriggerLog

    with Session(get_engine()) as session:
        row = RefillTriggerLog(
            triggered_at=datetime.now(timezone.utc).isoformat(),
            event_source=event_source,
            target_vibe_id=target_vibe_id,
            candidates_evaluated=candidates,
            picks_made=picks,
            latency_ms=latency_ms,
            cost_estimate_usd=cost_usd,
            breaker_tripped=breaker_tripped,
            error=error,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        return row.id  # type: ignore[return-value]


def _read_plex_creds_sync() -> Tuple[str, str]:
    """Read decrypted Plex URL + token. Returns ('', '') if not configured —
    callers should skip Plex push in that case (smoke-test compatibility)."""
    from app.services.settings_service import (
        get_decrypted_credential, get_setting,
    )

    with Session(get_engine()) as session:
        ps = get_setting(session, "plex")
        if ps is None or not ps.is_configured:
            return ("", "")
        tok = get_decrypted_credential(session, "plex") or ""
        return (ps.url or "", tok)


def _get_anthropic_client_sync():
    """Lazy-construct AnthropicClient from settings_service decrypted api_key.

    Phase 7.1: kept for Plan 02 (discovery LLM call body) — Plan 01's SQL
    refill never invokes this. Tests can monkeypatch the public
    ``_get_anthropic_client`` attribute below to inject a mock client.
    Suffixed ``_sync`` to satisfy the Phase 5 D-09 AST invariant
    (Session(get_engine()) blocks live in ``_*_sync`` helpers).
    """
    from app.services.anthropic_client import get_anthropic_client_v2

    with Session(get_engine()) as session:
        return get_anthropic_client_v2(session)


def _get_anthropic_client():
    """Async-friendly wrapper that runs the sync constructor in a worker
    thread (Phase 5 D-09). Tests can monkeypatch THIS attribute to inject a
    mock client without going through the settings table.
    """
    return _get_anthropic_client_sync()


def _read_vibe_pool_weights_sync() -> List[Tuple[int, float]]:
    """D-B1 — return [(vibe_id, library_share), ...] proportional to
    TrackVibe member count per ACTIVE vibe (Vibe.is_active = 1). If 40%
    of TrackVibe rows live in vibe X, ~12 of 30 picks come from X.
    Reflects overall taste shape; does NOT detect "current vibe" from a
    play event (avoids the multi-vibe-membership problem).

    Phase 7.1 Blocker #7 — archived vibes (is_active=False) MUST be
    excluded so a deactivated vibe's tracks never get re-surfaced. The
    WHERE v.is_active = 1 clause is symmetric with
    ``_read_top_n_for_vibe_sync`` so the two helpers cannot disagree
    about vibe eligibility.
    """
    with Session(get_engine()) as session:
        row_pairs = session.execute(
            text(
                """
                SELECT v.id AS vibe_id, COUNT(tv.track_id) AS member_count
                FROM vibe v
                LEFT JOIN trackvibe tv ON tv.vibe_id = v.id
                WHERE v.is_active = 1
                GROUP BY v.id
                """
            )
        ).all()
        total = sum(r[1] or 0 for r in row_pairs) or 1
        return [
            (int(r[0]), (r[1] or 0) / total) for r in row_pairs
        ]


def _read_top_n_for_vibe_sync(
    vibe_id: int, n: int = TOP_N_PER_VIBE,
) -> List[dict]:
    """D-B2 — return the N closest-to-centroid TrackVibe rows for the
    given vibe, ordered ASC by distance, joined with track metadata.
    Excludes tracks already in the mirror, ``hard_track`` / ``hard_artist``
    excluded artists/tracks, and tracks surfaced within the 14-day
    SuggestionHistory window.

    Phase 7.1 Blocker #7 — also excludes ALL members if the vibe itself
    is archived (Vibe.is_active = 0). The JOIN + WHERE v.is_active = 1
    clause is symmetric with ``_read_vibe_pool_weights_sync`` so the two
    helpers cannot disagree about vibe eligibility.
    """
    fourteen_days_ago = (
        datetime.now(timezone.utc) - timedelta(days=SUGGESTIONS_TRACK_REPEAT_DAYS)
    ).isoformat()
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                """
                SELECT t.id AS track_id, t.plex_rating_key, t.title,
                       t.artist, tv.distance, tv.vibe_id
                FROM trackvibe tv
                JOIN track t ON t.id = tv.track_id
                JOIN vibe v ON v.id = tv.vibe_id
                WHERE tv.vibe_id = :vid
                  AND v.is_active = 1
                  AND t.id NOT IN (
                      SELECT track_id FROM suggestionsmirror
                  )
                  AND t.id NOT IN (
                      SELECT track_id FROM negativesignal
                      WHERE signal_type = 'hard_track'
                        AND track_id IS NOT NULL
                  )
                  AND t.artist NOT IN (
                      SELECT artist FROM negativesignal
                      WHERE signal_type = 'hard_artist'
                        AND recovery_pending = 1
                        AND artist IS NOT NULL
                  )
                  AND t.id NOT IN (
                      SELECT track_id FROM suggestionhistory
                      WHERE surfaced_at >= :fourteen_days_ago
                  )
                ORDER BY tv.distance ASC
                LIMIT :n
                """
            ),
            {
                "vid": vibe_id,
                "n": n,
                "fourteen_days_ago": fourteen_days_ago,
            },
        ).all()
        return [
            {
                "track_id": int(r[0]),
                "plex_rating_key": r[1],
                "title": r[2],
                "artist": r[3],
                "distance": float(r[4] or 0.0),
                "vibe_id": int(r[5]),
            }
            for r in rows
        ]


def _read_top_n_unrated_for_vibe_sync(
    vibe_id: int, n: int = TOP_N_PER_VIBE,
) -> List[dict]:
    """Companion to :func:`_read_top_n_for_vibe_sync` that returns the N
    closest-to-centroid UNRATED tracks for the given vibe.

    Why this exists: ``TrackVibe`` rows are only populated for rated
    tracks (``vibe_service._slot_track_inner`` returns early when
    ``user_rating in (None, 0, 0.0)``), so the rated helper's query
    surfaces 5-star library tracks instead of unrated/unlistened content.
    The Suggestions queue is intended as a discovery surface — rated
    tracks already have a home in their vibe playlists.

    Distance is computed in z-score normalized space using mean/std of
    ACTIVE vibe centroids, matching the metric used by
    ``vibe_service._slot_track_inner``. SQLite does the arithmetic
    inline via bind params; no temporary tables.

    Exclusion lists mirror the rated helper: mirror dupes,
    ``hard_track`` / ``hard_artist`` negatives with recovery_pending,
    and the 14-day SuggestionHistory window. Phase 10 (SUGG-19 / D-12):
    skip-heavy tracks (``skip_count >= SUGGESTIONS_SKIP_MIN`` AND
    ``skip_count >= view_count``) are excluded too; NULL skip_count never
    excludes. Rated-song (any album) exclusion happens in Python in
    :func:`refill_mirror_sql` (D-07).
    """
    fourteen_days_ago = (
        datetime.now(timezone.utc) - timedelta(days=SUGGESTIONS_TRACK_REPEAT_DAYS)
    ).isoformat()

    with Session(get_engine()) as session:
        centroid_rows = session.execute(
            text(
                """
                SELECT id, centroid_energy, centroid_tempo,
                       centroid_danceability, centroid_valence
                FROM vibe
                WHERE is_active = 1
                  AND centroid_energy IS NOT NULL
                  AND centroid_tempo IS NOT NULL
                  AND centroid_danceability IS NOT NULL
                  AND centroid_valence IS NOT NULL
                """
            )
        ).all()
        if not centroid_rows:
            return []

        target_idx = next(
            (i for i, r in enumerate(centroid_rows) if int(r[0]) == vibe_id),
            None,
        )
        if target_idx is None:
            return []

        matrix = np.array(
            [[r[1], r[2], r[3], r[4]] for r in centroid_rows], dtype=float
        )
        mean = matrix.mean(axis=0)
        std = matrix.std(axis=0)
        safe_std = np.where(std < _STD_FLOOR, _STD_FLOOR, std)
        target_norm = (matrix[target_idx] - mean) / safe_std
        cn_e, cn_t, cn_d, cn_v = target_norm.tolist()

        rows = session.execute(
            text(
                """
                SELECT t.id, t.plex_rating_key, t.title, t.artist,
                       (
                         ((t.energy - :me) / :se - :cn_e)
                           * ((t.energy - :me) / :se - :cn_e)
                         + ((t.tempo - :mt) / :st - :cn_t)
                           * ((t.tempo - :mt) / :st - :cn_t)
                         + ((t.danceability - :md) / :sd - :cn_d)
                           * ((t.danceability - :md) / :sd - :cn_d)
                         + ((t.valence - :mv) / :sv - :cn_v)
                           * ((t.valence - :mv) / :sv - :cn_v)
                       ) AS dist_sq
                FROM track t
                WHERE t.energy IS NOT NULL
                  AND t.tempo IS NOT NULL
                  AND t.danceability IS NOT NULL
                  AND t.valence IS NOT NULL
                  AND (t.user_rating IS NULL OR t.user_rating = 0)
                  AND t.id NOT IN (
                      SELECT track_id FROM suggestionsmirror
                  )
                  AND t.id NOT IN (
                      SELECT track_id FROM negativesignal
                      WHERE signal_type = 'hard_track'
                        AND track_id IS NOT NULL
                  )
                  AND t.artist NOT IN (
                      SELECT artist FROM negativesignal
                      WHERE signal_type = 'hard_artist'
                        AND recovery_pending = 1
                        AND artist IS NOT NULL
                  )
                  AND t.id NOT IN (
                      SELECT track_id FROM suggestionhistory
                      WHERE surfaced_at >= :fourteen_days_ago
                  )
                  AND NOT (
                      t.skip_count IS NOT NULL
                      AND t.skip_count >= :skip_min
                      AND t.skip_count >= COALESCE(t.view_count, 0)
                  )
                ORDER BY dist_sq ASC
                LIMIT :n
                """
            ),
            {
                "me": float(mean[0]), "se": float(safe_std[0]),
                "mt": float(mean[1]), "st": float(safe_std[1]),
                "md": float(mean[2]), "sd": float(safe_std[2]),
                "mv": float(mean[3]), "sv": float(safe_std[3]),
                "cn_e": float(cn_e), "cn_t": float(cn_t),
                "cn_d": float(cn_d), "cn_v": float(cn_v),
                "fourteen_days_ago": fourteen_days_ago,
                "skip_min": SUGGESTIONS_SKIP_MIN,
                "n": n,
            },
        ).all()

        return [
            {
                "track_id": int(r[0]),
                "plex_rating_key": r[1],
                "title": r[2],
                "artist": r[3],
                "distance": float(
                    np.sqrt(max(0.0, float(r[4] or 0.0)))
                ),
                "vibe_id": vibe_id,
                "source": "vibe_fit",
            }
            for r in rows
        ]


# ---------------------------------------------------------------------------
# Phase 11 — share-based queue mix: pure helpers + pool readers
# ---------------------------------------------------------------------------


def normalize_source(source: Optional[str]) -> str:
    """D-01/D-02: fold a mirror ``source`` into one of :data:`SHARE_SOURCES`.
    NULL (legacy rows), ``discovery`` and unknown values count as vibe_fit.
    """
    if source in _SPECIAL_SHARE_FRACTIONS:
        return source  # type: ignore[return-value]
    return "vibe_fit"


def share_targets(target: int = SUGGESTIONS_TARGET_SIZE) -> Dict[str, int]:
    """D-03: per-share slot targets. Specials get ``round(share * target)``;
    vibe_fit takes the remainder so the values always sum to ``target``.
    """
    specials = {
        name: int(round(frac * target))
        for name, frac in _SPECIAL_SHARE_FRACTIONS.items()
    }
    out = {"vibe_fit": target - sum(specials.values())}
    out.update(specials)
    return {name: out[name] for name in SHARE_SOURCES}


def allocate_share_slots(
    deficit: int,
    current_counts: Dict[str, int],
    target: int = SUGGESTIONS_TARGET_SIZE,
) -> Dict[str, int]:
    """D-04: split a refill ``deficit`` across shares against the queue's
    CURRENT composition. Special shares are filled up to (never above)
    their remaining want, largest want first (ties broken by
    :data:`SPECIAL_SHARE_PRIORITY`); the rest goes to vibe_fit.
    """
    remaining = max(0, int(deficit))
    targets = share_targets(target)
    wants = {
        name: max(0, targets[name] - int(current_counts.get(name, 0) or 0))
        for name in SPECIAL_SHARE_PRIORITY
    }
    order = sorted(
        SPECIAL_SHARE_PRIORITY,
        key=lambda n: (-wants[n], SPECIAL_SHARE_PRIORITY.index(n)),
    )
    alloc = {name: 0 for name in SHARE_SOURCES}
    for name in order:
        give = min(wants[name], remaining)
        alloc[name] = give
        remaining -= give
    alloc["vibe_fit"] = remaining
    return alloc


def _read_mirror_source_counts_sync() -> Dict[str, int]:
    """Current queue composition per share (NULL / discovery → vibe_fit)."""
    counts = {name: 0 for name in SHARE_SOURCES}
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                "SELECT source, COUNT(*) FROM suggestionsmirror "
                "GROUP BY source"
            )
        ).all()
    for source, n in rows:
        counts[normalize_source(source)] += int(n or 0)
    return counts


# Shared candidate exclusions for every share pool (alias ``t``). Module
# constant — never built from track data (T-11-01); all values are bound.
_SHARE_POOL_EXCLUSIONS_SQL = """
                  AND t.id NOT IN (
                      SELECT track_id FROM suggestionsmirror
                  )
                  AND t.id NOT IN (
                      SELECT track_id FROM negativesignal
                      WHERE signal_type = 'hard_track'
                        AND track_id IS NOT NULL
                  )
                  AND t.artist NOT IN (
                      SELECT artist FROM negativesignal
                      WHERE signal_type = 'hard_artist'
                        AND recovery_pending = 1
                        AND artist IS NOT NULL
                  )
                  AND t.id NOT IN (
                      SELECT track_id FROM suggestionhistory
                      WHERE surfaced_at >= :repeat_cutoff
                  )
"""

# Phase 10 SUGG-19 / D-12 skip rule (bound to :skip_min).
_SKIP_HEAVY_EXCLUSION_SQL = """
                  AND NOT (
                      t.skip_count IS NOT NULL
                      AND t.skip_count >= :skip_min
                      AND t.skip_count >= COALESCE(t.view_count, 0)
                  )
"""


def _cutoff_iso(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _date_part(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return str(value)[:10]


def _share_pick(row, source: str, rationale: str) -> dict:
    return {
        "track_id": int(row[0]),
        "plex_rating_key": row[1],
        "title": row[2],
        "artist": row[3],
        "distance": None,
        "vibe_id": None,
        "source": source,
        "rationale": rationale,
    }


def _read_popular_unrated_pool_sync(
    n: int = SUGGESTIONS_SHARE_POOL_LIMIT,
) -> List[dict]:
    """D-06 popular-unrated pool: unrated, not skip-heavy tracks ranked
    1..SUGGESTIONS_POPULAR_MAX_RANK within their own artist (Phase 10
    ``artist_popularity_rank``), rank 1 first. Never global rating_count
    ordering ("or it'll all be Coldplay"). No audio-feature requirement.
    """
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                """
                SELECT t.id, t.plex_rating_key, t.title, t.artist,
                       t.artist_popularity_rank
                FROM track t
                WHERE (t.user_rating IS NULL OR t.user_rating = 0)
                  AND t.artist_popularity_rank IS NOT NULL
                  AND t.artist_popularity_rank <= :max_rank
                """
                + _SKIP_HEAVY_EXCLUSION_SQL
                + _SHARE_POOL_EXCLUSIONS_SQL
                + """
                ORDER BY t.artist_popularity_rank ASC, RANDOM()
                LIMIT :n
                """
            ),
            {
                "max_rank": SUGGESTIONS_POPULAR_MAX_RANK,
                "skip_min": SUGGESTIONS_SKIP_MIN,
                "repeat_cutoff": _cutoff_iso(SUGGESTIONS_TRACK_REPEAT_DAYS),
                "n": n,
            },
        ).all()
    return [
        _share_pick(
            r, "popular",
            f"Popular unrated: #{int(r[4])} for {r[3] or 'this artist'}",
        )
        for r in rows
    ]


def _read_rediscovery_pool_sync(
    n: int = SUGGESTIONS_REDISCOVERY_SAMPLE,
) -> List[dict]:
    """D-07 rediscovery pool: rated tracks (``user_rating > 0``) not played
    in SUGGESTIONS_REDISCOVERY_MIN_DAYS+ days (or never played),
    least-recently-played first with NULL last. No skip filter (rated
    tracks are wanted); no audio-feature requirement.
    """
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                """
                SELECT t.id, t.plex_rating_key, t.title, t.artist,
                       t.last_viewed_at
                FROM track t
                WHERE t.user_rating > 0
                  AND (t.last_viewed_at IS NULL
                       OR t.last_viewed_at < :played_cutoff)
                """
                + _SHARE_POOL_EXCLUSIONS_SQL
                + """
                ORDER BY (t.last_viewed_at IS NULL) ASC,
                         t.last_viewed_at ASC
                LIMIT :n
                """
            ),
            {
                "played_cutoff": _cutoff_iso(SUGGESTIONS_REDISCOVERY_MIN_DAYS),
                "repeat_cutoff": _cutoff_iso(SUGGESTIONS_TRACK_REPEAT_DAYS),
                "n": n,
            },
        ).all()
    return [
        _share_pick(
            r, "rediscovery",
            f"Rediscovered favorite (last played {_date_part(r[4]) or 'never'})",
        )
        for r in rows
    ]


def _read_new_arrival_pool_sync(
    n: int = SUGGESTIONS_SHARE_POOL_LIMIT,
) -> List[dict]:
    """D-08 new-arrival pool: unrated, not skip-heavy tracks added in the
    last SUGGESTIONS_NEW_ARRIVAL_DAYS days, newest first. No audio-feature
    requirement (new arrivals may not be analyzed yet).
    """
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                """
                SELECT t.id, t.plex_rating_key, t.title, t.artist,
                       t.added_at
                FROM track t
                WHERE (t.user_rating IS NULL OR t.user_rating = 0)
                  AND t.added_at IS NOT NULL
                  AND t.added_at >= :added_cutoff
                """
                + _SKIP_HEAVY_EXCLUSION_SQL
                + _SHARE_POOL_EXCLUSIONS_SQL
                + """
                ORDER BY t.added_at DESC
                LIMIT :n
                """
            ),
            {
                "added_cutoff": _cutoff_iso(SUGGESTIONS_NEW_ARRIVAL_DAYS),
                "skip_min": SUGGESTIONS_SKIP_MIN,
                "repeat_cutoff": _cutoff_iso(SUGGESTIONS_TRACK_REPEAT_DAYS),
                "n": n,
            },
        ).all()
    return [
        _share_pick(r, "new_arrival", f"New arrival (added {_date_part(r[4])})")
        for r in rows
    ]


def _count_skip_excluded_tracks_sync() -> int:
    """SUGG-19 observability: library-wide count of UNRATED tracks the
    D-12 skip rule removes from candidate pools. The skip filter itself is
    SQL-side, so this count is the "excluded by skip filter" figure logged
    once per refill / discovery pool read.
    """
    with Session(get_engine()) as session:
        return int(
            session.execute(
                text(
                    """
                    SELECT COUNT(*) FROM track
                    WHERE (user_rating IS NULL OR user_rating = 0)
                      AND skip_count IS NOT NULL
                      AND skip_count >= :skip_min
                      AND skip_count >= COALESCE(view_count, 0)
                    """
                ),
                {"skip_min": SUGGESTIONS_SKIP_MIN},
            ).scalar()
            or 0
        )


def _artist_key(artist: Optional[str]) -> str:
    """Normalized artist identity (matches the discovery dedupe idiom)."""
    return (artist or "").strip().casefold()


def _read_artist_diversity_state_sync() -> Tuple[Dict[str, int], set]:
    """261128-ee3 — return ``(artist_counts, cooldown_artists)``.

    ``artist_counts``: normalized artist → tracks currently in the mirror.
    ``cooldown_artists``: normalized artists surfaced in the last
    :data:`SUGGESTIONS_ARTIST_COOLDOWN_DAYS` days (SuggestionHistory).
    """
    cutoff = (
        datetime.now(timezone.utc)
        - timedelta(days=SUGGESTIONS_ARTIST_COOLDOWN_DAYS)
    ).isoformat()
    with Session(get_engine()) as session:
        mirror_rows = session.execute(
            text(
                """
                SELECT t.artist FROM suggestionsmirror sm
                JOIN track t ON t.id = sm.track_id
                """
            )
        ).all()
        recent_rows = session.execute(
            text(
                """
                SELECT DISTINCT t.artist FROM suggestionhistory sh
                JOIN track t ON t.id = sh.track_id
                WHERE sh.surfaced_at >= :cutoff
                """
            ),
            {"cutoff": cutoff},
        ).all()
    counts: Dict[str, int] = {}
    for (artist,) in mirror_rows:
        key = _artist_key(artist)
        if key:
            counts[key] = counts.get(key, 0) + 1
    cooldown = {_artist_key(a) for (a,) in recent_rows if _artist_key(a)}
    return counts, cooldown


def select_diverse_picks(
    pool: List[dict],
    n: int,
    artist_counts: Dict[str, int],
    cooldown_artists: set,
    max_per_artist: int = SUGGESTIONS_MAX_PER_ARTIST,
    rng=None,
    song_keys_taken: Optional[set] = None,
) -> List[dict]:
    """261128-ee3 — choose ``n`` picks from a distance-ordered ``pool``.

    1. Rank-weighted random order (Efraimidis–Spirakis keys, weight
       ``1/sqrt(rank+1)``): close matches are favored but the whole pool is
       reachable, instead of a uniform draw from a fixed top-100.
    2. Pass 1 takes artists under the per-artist cap AND not in cooldown;
       pass 2 drops the cooldown; pass 3 drops the cap. So small or
       single-artist libraries still fill the queue.

    Mutates ``artist_counts`` so the cap holds across vibes in one refill.
    Tracks with no artist are never capped.

    Phase 10 (SUGG-16 / D-09): when ``song_keys_taken`` is given, entries
    whose :func:`song_key` is already in the set are skipped, and every
    chosen pick's key is added (mutated in place, like ``artist_counts``)
    so no two copies of one song land in the queue. ``None`` keeps the
    pre-Phase-10 behavior unchanged.
    """
    import random as _random

    rng = rng or _random
    if n <= 0 or not pool:
        return []
    keyed = []
    for rank, p in enumerate(pool):
        weight = 1.0 / ((rank + 1) ** 0.5)
        u = rng.random() or 1e-12
        keyed.append((u ** (1.0 / weight), rank, p))
    keyed.sort(key=lambda x: x[0], reverse=True)
    ordered = [p for _, _, p in keyed]

    chosen: List[dict] = []
    taken: set = set()
    for use_cooldown, use_cap in ((True, True), (False, True), (False, False)):
        for p in ordered:
            if len(chosen) >= n:
                return chosen
            if p["track_id"] in taken:
                continue
            skey = None
            if song_keys_taken is not None:
                skey = song_key(p.get("artist"), p.get("title"))
                if skey in song_keys_taken:
                    continue
            key = _artist_key(p.get("artist"))
            if key:
                if use_cooldown and key in cooldown_artists:
                    continue
                if use_cap and artist_counts.get(key, 0) >= max_per_artist:
                    continue
                artist_counts[key] = artist_counts.get(key, 0) + 1
            chosen.append(p)
            taken.add(p["track_id"])
            if skey is not None:
                song_keys_taken.add(skey)
    return chosen


def _write_sql_refill_results_sync(
    picks: List[dict],
    event_source: str = "sql_refill",
    latency_ms: int = 0,
) -> int:
    """Phase 7.1 — persist refill outcome inside one Session. Takes the
    new pick shape (dict with ``track_id``, ``distance``, ``vibe_id``,
    ``plex_rating_key``) directly. Persists:

    1. RefillTriggerLog row → ``refill_id`` (cost_estimate_usd=0.0,
       breaker_tripped=False; the SQL refill path never invokes the LLM
       or the cost breaker).
    2. SuggestionsMirror row per pick (INSERT OR IGNORE on UNIQUE
       track_id; race-safe with drain).
    3. SuggestionHistory row per pick (refill_id matches; powers the
       14-day exclusion window in subsequent refills).

    ``rationale`` is set to a deterministic SQL-derived string
    ("Closest match for {vibe_name} (distance {d:.3f})") since there is
    no LLM to author one. Plan 02's discovery picks will overwrite this
    field with an LLM-authored rationale when applicable.

    Phase 11 (D-02): each pick's ``source`` key (share tag) is persisted
    to ``suggestionsmirror.source`` (default ``vibe_fit``). Share picks
    may carry their own ``rationale``; ``vibe_id`` / ``distance`` may be
    absent (NULL).
    """
    from app.models.suggestions import (
        RefillTriggerLog, SuggestionHistory,
    )
    from app.models.vibe import Vibe

    now_iso = datetime.now(timezone.utc).isoformat()
    with Session(get_engine()) as session:
        log = RefillTriggerLog(
            triggered_at=now_iso,
            event_source=event_source,
            target_vibe_id=None,
            candidates_evaluated=len(picks),
            picks_made=len(picks),
            latency_ms=latency_ms,
            cost_estimate_usd=0.0,
            breaker_tripped=False,
        )
        session.add(log)
        session.commit()
        session.refresh(log)
        refill_id = log.id

        vibe_names: dict = {
            int(v.id): v.name
            for v in session.exec(select(Vibe)).all()
            if v.id is not None
        }

        max_pos = session.execute(
            text("SELECT COALESCE(MAX(position), -1) FROM suggestionsmirror")
        ).first()
        next_pos = int((max_pos[0] if max_pos else -1) or -1) + 1

        for pick in picks:
            vibe_id = pick.get("vibe_id")
            distance = pick.get("distance")
            rationale = pick.get("rationale")
            if not rationale:
                vname = vibe_names.get(vibe_id, "vibe")
                if distance is not None:
                    rationale = (
                        f"Closest match for {vname} "
                        f"(distance {distance:.3f})"
                    )
                else:
                    rationale = f"Closest match for {vname}"
            session.execute(
                text(
                    """
                    INSERT OR IGNORE INTO suggestionsmirror
                        (track_id, position, added_at, rationale,
                         vibe_id, score, source)
                    VALUES (:tid, :pos, :added, :rat, :vid, :score, :src)
                    """
                ),
                {
                    "tid": pick["track_id"],
                    "pos": next_pos,
                    "added": now_iso,
                    "rat": rationale,
                    "vid": vibe_id,
                    "score": distance,
                    "src": pick.get("source") or "vibe_fit",
                },
            )
            next_pos += 1
            session.add(SuggestionHistory(
                track_id=pick["track_id"],
                surfaced_at=now_iso,
                refill_id=refill_id,
            ))
        session.commit()
        return int(refill_id)  # type: ignore[return-value]


async def _pick_vibe_fit(
    vibe_target: int,
    weights: List[Tuple[int, float]],
    artist_counts: Dict[str, int],
    cooldown_artists: set,
    rated_keys: set,
    song_keys_taken: set,
    chosen_ids: set,
) -> Tuple[List[dict], int]:
    """Phase 10 two-pass vibe-fit picker (moved out of refill_mirror_sql in
    Phase 11). Returns ``(picks, rated_excluded)``.

    ``vibe_target`` = the vibe_fit share allocation plus any special-share
    overflow (D-05). Mutates the shared variety state (``artist_counts``,
    ``song_keys_taken``, ``chosen_ids``) so caps and dedupe hold across
    every share in one refill.
    """
    # Allocate vibe_target across vibes proportional to library share.
    # Largest-fractional-remainder rounding so allocation sums to target.
    raw = [(vid, share * vibe_target) for vid, share in weights]
    floored = [(vid, int(amount), amount - int(amount)) for vid, amount in raw]
    allocated = sum(f for _, f, _ in floored)
    remainder = vibe_target - allocated
    floored.sort(key=lambda x: x[2], reverse=True)
    allocations: dict = {}
    for i, (vid, base, _frac) in enumerate(floored):
        extra = 1 if i < remainder else 0
        allocations[vid] = base + extra

    # Candidates are unrated tracks (260516-uvr); distance is computed
    # against the vibe centroid. Phase 10 (SUGG-15 / D-08): rated-song
    # filter applied; an empty vibe's share is refilled from the other
    # vibes' pools in the bounded second pass below.
    picks: List[dict] = []
    rated_excluded = 0
    filtered_pools: Dict[int, List[dict]] = {}
    for vid, n_picks in allocations.items():
        if n_picks <= 0:
            continue
        raw_pool = await asyncio.to_thread(
            _read_top_n_unrated_for_vibe_sync, vid, TOP_N_PER_VIBE,
        )
        pool = [
            p for p in raw_pool
            if song_key(p.get("artist"), p.get("title")) not in rated_keys
        ]
        rated_excluded += len(raw_pool) - len(pool)
        filtered_pools[vid] = pool
        pool = [p for p in pool if p["track_id"] not in chosen_ids]
        if not pool:
            continue
        chosen = select_diverse_picks(
            pool, n_picks, artist_counts, cooldown_artists,
            song_keys_taken=song_keys_taken,
        )
        chosen_ids.update(p["track_id"] for p in chosen)
        picks.extend(chosen)

    # Bounded second pass (exactly one): when a vibe's pool was empty or
    # exhausted, its share is filled from the other ACTIVE vibes' pools,
    # heaviest vibe first. Vibes allocated 0 picks in the first pass (common
    # on a deficit-1 play refill) are fetched lazily here — otherwise a single
    # empty heaviest vibe would leave the queue short forever (review CR-01).
    if len(picks) < vibe_target:
        remaining = vibe_target - len(picks)
        for vid, _share in sorted(weights, key=lambda w: w[1], reverse=True):
            if remaining <= 0:
                break
            if vid not in filtered_pools:
                raw_pool = await asyncio.to_thread(
                    _read_top_n_unrated_for_vibe_sync, vid, TOP_N_PER_VIBE,
                )
                fetched = [
                    p for p in raw_pool
                    if song_key(p.get("artist"), p.get("title"))
                    not in rated_keys
                ]
                rated_excluded += len(raw_pool) - len(fetched)
                filtered_pools[vid] = fetched
            pool = [
                p for p in filtered_pools[vid]
                if p["track_id"] not in chosen_ids
            ]
            if not pool:
                continue
            chosen = select_diverse_picks(
                pool, remaining, artist_counts, cooldown_artists,
                song_keys_taken=song_keys_taken,
            )
            chosen_ids.update(p["track_id"] for p in chosen)
            picks.extend(chosen)
            remaining -= len(chosen)
    return picks, rated_excluded


_refill_lock: Optional[asyncio.Lock] = None
_refill_lock_loop = None


def _get_refill_lock() -> asyncio.Lock:
    """One refill at a time per event loop (review 11 WR-02): the event
    dispatcher, scheduler and api_vibes can trigger overlapping refills,
    which would read the same deficit/composition and over-fill the queue
    or break the rediscovery cap. Created lazily per loop (Py3.9 binds a
    Lock to the loop current at construction)."""
    global _refill_lock, _refill_lock_loop
    loop = asyncio.get_event_loop()
    if _refill_lock is None or _refill_lock_loop is not loop:
        _refill_lock = asyncio.Lock()
        _refill_lock_loop = loop
    return _refill_lock


async def refill_mirror_sql(
    target: int = SUGGESTIONS_TARGET_SIZE,
) -> RefillResult:
    """Serialized entry point — see :func:`_refill_mirror_sql_unlocked`."""
    async with _get_refill_lock():
        return await _refill_mirror_sql_unlocked(target)


async def _refill_mirror_sql_unlocked(
    target: int = SUGGESTIONS_TARGET_SIZE,
) -> RefillResult:
    """Phase 7.1 SUGG-12 — SQL-driven mirror refill. Replaces the deleted
    Phase 7 LLM-ranking entry point. Free, instant, no LLM tokens consumed.

    Algorithm (D-B1 + D-B2):
      1. Compute current deficit (target - SuggestionsMirror.count()).
         If deficit ≤ 0: no-op, return RefillResult(picks_made=0).
      2. Read library-share weights per ACTIVE vibe (D-B1; archived
         vibes excluded).
      3. Allocate the deficit across vibes proportionally; round up so
         the sum reaches deficit (largest-fractional-remainder rounding).
      4. For each vibe with allocation > 0: fetch the top-N closest
         tracks (D-B2; archived vibes return []), then pick via
         :func:`select_diverse_picks` — rank-weighted random order, max
         2 per artist across the queue, artists surfaced in the last 7
         days deprioritized (261128-ee3). Variety without destroying
         taste-fit.
      5. Persist picks via ``_write_sql_refill_results_sync``.
      6. Mirror the canonical Plex push branch from the deleted Phase 7
         LLM-ranking entry point: read ManagedPlaylist(kind='suggestions');
         if missing, log + skip; if plex_rating_key=='' (sentinel) call
         ``_materialize_suggestions_plex_playlist(plex_url, plex_token,
         rating_keys)``; else call ``update_playlist_items(plex_url,
         plex_token, mp.plex_rating_key, rating_keys)``.

    Phase 11 (D-04..D-11): after the active-vibes check the deficit is
    split across shares (vibe_fit / popular / rediscovery / new_arrival)
    against the queue's current composition via
    :func:`allocate_share_slots`. Special shares are picked from their SQL
    pools first; any shortfall overflows into the vibe-fit two-pass
    (:func:`_pick_vibe_fit`). All shares share one artist cap / cooldown /
    song-dedupe state. The batch is shuffled before positions are written
    and one ``refill shares:`` INFO line records allocated vs actual.

    Returns a ``RefillResult`` with ``breaker_tripped=False`` always —
    SQL refill never trips a breaker (there is no LLM cost to gate).
    """
    import time as _time

    global _status
    start = _time.monotonic()

    current = await asyncio.to_thread(_count_mirror_rows_sync)
    deficit = max(0, target - current)
    if deficit <= 0:
        return RefillResult(
            picks_made=0,
            shortlist_size=0,
            latency_ms=0,
            cost_usd=0.0,
            breaker_tripped=False,
        )

    weights = await asyncio.to_thread(_read_vibe_pool_weights_sync)
    if not weights:
        # No active vibes → nothing to refill from. Log a trigger row
        # for observability (zero picks).
        await asyncio.to_thread(
            _insert_refill_trigger_log_sync,
            "sql_refill", 0, 0,
            int((_time.monotonic() - start) * 1000),
            0.0, False, None, None,
        )
        return RefillResult(
            picks_made=0,
            shortlist_size=0,
            latency_ms=int((_time.monotonic() - start) * 1000),
            cost_usd=0.0,
            breaker_tripped=False,
        )

    # Phase 11 (D-04) — split the deficit across shares against the queue's
    # CURRENT composition (legacy NULL / discovery rows count as vibe_fit).
    current_counts = await asyncio.to_thread(_read_mirror_source_counts_sync)
    share_alloc = allocate_share_slots(deficit, current_counts, target)

    picks: List[dict] = []
    # 261128-ee3 / Phase 10 / Phase 11 D-05 — ONE set of variety state shared
    # by every share in this refill, seeded from what's already queued:
    # per-artist cap + cooldown, rated-song keys, song-key dedupe, chosen ids.
    artist_counts, cooldown_artists = await asyncio.to_thread(
        _read_artist_diversity_state_sync
    )
    rated_keys = await asyncio.to_thread(read_rated_song_keys_sync)
    song_keys_taken = await asyncio.to_thread(read_mirror_song_keys_sync)
    rated_excluded = 0
    chosen_ids: set = set()

    # Special shares (D-06..D-08). A pool is only fetched when its share was
    # allocated slots, so the common deficit-1 vibe_fit refill stays cheap.
    pool_readers = {
        "popular": _read_popular_unrated_pool_sync,
        "new_arrival": _read_new_arrival_pool_sync,
        "rediscovery": _read_rediscovery_pool_sync,
    }
    actual: Dict[str, int] = {name: 0 for name in SHARE_SOURCES}
    filtered_special_pools: Dict[str, List[dict]] = {}

    async def _special_pool(share: str) -> List[dict]:
        nonlocal rated_excluded
        if share not in filtered_special_pools:
            raw_pool = await asyncio.to_thread(pool_readers[share])
            if share == "rediscovery":
                # D-07: rediscovery picks are rated by design — no rated-song
                # filter. Song-key dedupe still applies via song_keys_taken.
                pool = list(raw_pool)
            else:
                pool = [
                    p for p in raw_pool
                    if song_key(p.get("artist"), p.get("title"))
                    not in rated_keys
                ]
                rated_excluded += len(raw_pool) - len(pool)
            filtered_special_pools[share] = pool
        return [
            p for p in filtered_special_pools[share]
            if p["track_id"] not in chosen_ids
        ]

    # Special shares in allocation order (largest want first). A share that
    # can't fill passes its shortfall to the NEXT special share that is still
    # under target (never above its want), and only what's left overflows to
    # vibe-fit — so an empty pool (e.g. no new arrivals this month) can't
    # starve rediscovery/popular on every deficit-1 play refill (review
    # 11 CR-02).
    targets = share_targets(target)
    wants = {
        s: max(0, targets[s] - int(current_counts.get(s, 0) or 0))
        for s in SPECIAL_SHARE_PRIORITY
    }
    order = sorted(
        SPECIAL_SHARE_PRIORITY,
        key=lambda n: (-wants[n], SPECIAL_SHARE_PRIORITY.index(n)),
    )
    carry = 0
    for share in order:
        budget = share_alloc.get(share, 0) + carry
        request = min(budget, wants[share])
        if request <= 0:
            carry = budget
            continue
        pool = await _special_pool(share)
        chosen = select_diverse_picks(
            pool, request, artist_counts, cooldown_artists,
            song_keys_taken=song_keys_taken,
        ) if pool else []
        chosen_ids.update(p["track_id"] for p in chosen)
        picks.extend(chosen)
        actual[share] = len(chosen)
        carry = budget - len(chosen)
    overflow = carry  # D-05: remaining shortfall -> vibe-fit

    # Vibe-fit (incl. overflow) — Phase 10 two-pass logic with lazy fetch of
    # unallocated vibes, so special-pool shortfalls never stall the queue.
    vibe_target = share_alloc["vibe_fit"] + overflow
    if vibe_target > 0:
        vibe_picks, vibe_rated_excluded = await _pick_vibe_fit(
            vibe_target, weights, artist_counts, cooldown_artists,
            rated_keys, song_keys_taken, chosen_ids,
        )
        picks.extend(vibe_picks)
        rated_excluded += vibe_rated_excluded
        actual["vibe_fit"] = len(vibe_picks)

    # Final backfill (review 11 CR-03): if vibe-fit ran dry too (e.g. unrated
    # tracks lack audio features — Phase 10 WR-01), top up from the popular
    # and new-arrival pools beyond their share rather than leave the queue
    # short. Never rediscovery — its 10% cap is a hard ceiling. Over-target
    # shares self-correct: their want is 0 on later refills.
    backfilled = 0
    for share in ("popular", "new_arrival"):
        missing = deficit - len(picks)
        if missing <= 0:
            break
        pool = await _special_pool(share)
        chosen = select_diverse_picks(
            pool, missing, artist_counts, cooldown_artists,
            song_keys_taken=song_keys_taken,
        ) if pool else []
        chosen_ids.update(p["track_id"] for p in chosen)
        picks.extend(chosen)
        actual[share] += len(chosen)
        backfilled += len(chosen)
    if backfilled:
        logger.info(
            "refill_mirror_sql: vibe-fit short; backfilled %d from "
            "popular/new_arrival", backfilled,
        )

    if len(picks) < deficit:
        logger.warning(
            "refill_mirror_sql: only %d/%d picks after second pass; "
            "candidate pools exhausted",
            len(picks), deficit,
        )

    skip_excluded = await asyncio.to_thread(_count_skip_excluded_tracks_sync)
    logger.info(
        "refill_mirror_sql filters: rated-song excluded=%d skip excluded=%d "
        "(unrated library-wide) picks=%d/%d",
        rated_excluded, skip_excluded, len(picks), deficit,
    )
    logger.info(
        "refill shares: vibe_fit=%d/%d popular=%d/%d rediscovery=%d/%d "
        "new_arrival=%d/%d overflow=%d",
        actual["vibe_fit"], vibe_target,
        actual["popular"], share_alloc["popular"],
        actual["rediscovery"], share_alloc["rediscovery"],
        actual["new_arrival"], share_alloc["new_arrival"],
        overflow,
    )

    # D-11: shuffle across shares so a large refill doesn't put every popular
    # pick in one block of the Plex playlist.
    random.shuffle(picks)

    # Persist picks + RefillTriggerLog row.
    latency_ms = int((_time.monotonic() - start) * 1000)
    if picks:
        await asyncio.to_thread(
            _write_sql_refill_results_sync,
            picks, "sql_refill", latency_ms,
        )
    else:
        # No candidates available across all vibes — log a no-op trigger.
        await asyncio.to_thread(
            _insert_refill_trigger_log_sync,
            "sql_refill", 0, 0, latency_ms,
            0.0, False, None, None,
        )

    # ========================================================================
    # Plex push — MIRROR the canonical branch from the deleted Phase 7
    # LLM-ranking refill (Phase 7.1 D-D1). Three positional args to
    # ``_materialize_suggestions_plex_playlist``; await it directly (already
    # async).
    # ========================================================================
    if picks:
        rating_keys = [p["plex_rating_key"] for p in picks]
        mp = await asyncio.to_thread(_find_suggestions_managed_playlist_sync)
        if mp is None:
            logger.warning(
                "refill_mirror_sql: no ManagedPlaylist(kind=suggestions) "
                "row found; bootstrap was likely skipped. Skipping Plex push."
            )
        elif not mp.plex_rating_key:
            # First non-empty refill: materialize the deferred Plex
            # playlist and update the sentinel row in-place.
            plex_url, plex_token = await asyncio.to_thread(_read_plex_creds_sync)
            await _materialize_suggestions_plex_playlist(
                plex_url, plex_token, rating_keys,
            )
        else:
            plex_url, plex_token = await asyncio.to_thread(_read_plex_creds_sync)
            try:
                await update_playlist_items(
                    plex_url, plex_token, mp.plex_rating_key, rating_keys,
                )
            except Exception as exc:
                # Self-heal (260517-shp): when the user deletes the Plex
                # playlist out from under us, fetchItem raises NotFound
                # and the previous best-effort log left the user stranded
                # forever (stale plex_rating_key references a deleted
                # playlist; every future refill fails). Detect that case
                # and re-materialize a new Plex playlist + update the
                # ManagedPlaylist row in place.
                #
                # We match on "not found" loosely (NotFound from plexapi,
                # 404 from raw HTTP) so a server-side rename also recovers.
                # PermissionError is intentionally NOT recovered — that
                # means is_managed_playlist returned False, which is an
                # OPS-06 / Pitfall 20 invariant violation.
                err_str = (type(exc).__name__ + " " + str(exc)).lower()
                from plexapi import exceptions as _plexex
                is_not_found = (
                    isinstance(exc, _plexex.NotFound)
                    or "notfound" in err_str
                    or "not found" in err_str
                    or "404" in err_str
                )
                if is_not_found and not isinstance(exc, PermissionError):
                    logger.warning(
                        "refill_mirror_sql: Plex playlist rk=%s vanished "
                        "(likely user-deleted); re-materializing and "
                        "updating ManagedPlaylist row.",
                        mp.plex_rating_key,
                    )
                    try:
                        await _materialize_suggestions_plex_playlist(
                            plex_url, plex_token, rating_keys,
                        )
                    except Exception:
                        logger.exception(
                            "refill_mirror_sql: re-materialize after "
                            "vanish-detect ALSO failed; mirror state is "
                            "the truth — next refill will retry."
                        )
                else:
                    logger.exception(
                        "refill_mirror_sql: Plex update_playlist_items "
                        "failed (not a vanish); mirror state is the "
                        "truth — Plex will reconcile on next refill."
                    )

    _status = SuggestionsServiceStatus(
        state="idle",
        last_bootstrap_at=_status.last_bootstrap_at,
        last_drain_at=_status.last_drain_at,
    )

    return RefillResult(
        picks_made=len(picks),
        shortlist_size=deficit,
        latency_ms=latency_ms,
        cost_usd=0.0,
        breaker_tripped=False,
    )



# ---------------------------------------------------------------------------
# Skip-tracking (D-11 / D-12 / D-13 / SUGG-08 / SUGG-09)
# ---------------------------------------------------------------------------


def _read_track_id_artist_sync(rating_key: str) -> Tuple[Optional[int], Optional[str]]:
    from app.models.track import Track

    with Session(get_engine()) as session:
        t = session.exec(
            select(Track).where(Track.plex_rating_key == rating_key)
        ).first()
        if t is None:
            return (None, None)
        return (t.id, t.artist)


def _insert_negative_signals_for_dismiss_sync(
    track_id: int, artist: Optional[str],
) -> None:
    from app.models.suggestions import NegativeSignal

    now_iso = datetime.now(timezone.utc).isoformat()
    with Session(get_engine()) as session:
        session.add(NegativeSignal(
            track_id=track_id, artist=None,
            signal_type="hard_track",
            created_at=now_iso,
            recovery_pending=False,
        ))
        if artist:
            session.add(NegativeSignal(
                track_id=None, artist=artist,
                signal_type="hard_artist",
                created_at=now_iso,
                recovery_pending=True,
            ))
        session.commit()


def _clear_hard_artist_recovery_sync(artist: str) -> int:
    from app.models.suggestions import NegativeSignal

    with Session(get_engine()) as session:
        rows = session.exec(
            select(NegativeSignal).where(
                NegativeSignal.artist == artist
            ).where(NegativeSignal.signal_type == "hard_artist")
        ).all()
        cleared = 0
        for r in rows:
            if r.recovery_pending:
                r.recovery_pending = False
                session.add(r)
                cleared += 1
        session.commit()
        return cleared


def _soft_negative_sweep_sync() -> int:
    """Sweep SuggestionHistory for rows >= 14 days old whose matching Track
    is unrated AND was played after surfaced_at. For each such track, insert
    a NegativeSignal(signal_type='soft') if not already present.
    """
    from app.models.suggestions import NegativeSignal, SuggestionHistory
    from app.models.track import Track

    cutoff_iso = (
        datetime.now(timezone.utc) - timedelta(days=14)
    ).isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()

    with Session(get_engine()) as session:
        old_rows = session.exec(
            select(SuggestionHistory).where(
                SuggestionHistory.surfaced_at < cutoff_iso
            )
        ).all()
        count = 0
        for sh in old_rows:
            t = session.exec(
                select(Track).where(Track.id == sh.track_id)
            ).first()
            if t is None:
                continue
            # Track must be unrated.
            if t.user_rating is not None and t.user_rating > 0:
                continue
            # Track must have been played after surfacing.
            if t.last_viewed_at is None or t.last_viewed_at <= sh.surfaced_at:
                continue
            # Already marked soft?
            existing = session.exec(
                select(NegativeSignal).where(
                    NegativeSignal.track_id == t.id
                ).where(NegativeSignal.signal_type == "soft")
            ).first()
            if existing is not None:
                continue
            session.add(NegativeSignal(
                track_id=t.id, artist=None,
                signal_type="soft",
                created_at=now_iso,
                recovery_pending=False,
            ))
            count += 1
        session.commit()
        return count


async def handle_dismiss_track(rating_key: str) -> None:
    """SUGG-09 / D-13 — write hard_track + hard_artist signals AND drain the
    track from the mirror.
    """
    if not rating_key:
        return
    track_id, artist = await asyncio.to_thread(
        _read_track_id_artist_sync, rating_key,
    )
    if track_id is None:
        logger.info(
            "handle_dismiss_track: unknown rating_key=%s; no signals written",
            rating_key,
        )
        return
    await asyncio.to_thread(
        _insert_negative_signals_for_dismiss_sync, track_id, artist,
    )
    await drain_track_from_mirror(rating_key)


async def handle_artist_rating_recovery(artist: str, rating: float) -> None:
    """D-13 — clear hard_artist recovery_pending when the user rates 3+ stars
    on any track by that artist. ``rating`` is the RAW 0-10 userRating
    (Phase 5 D-15 / Pitfall 2); 6.0 raw == 3.0 stars per
    ``stars_from_user_rating``.
    """
    if not artist:
        return
    if rating is None or rating < 6.0:
        return
    cleared = await asyncio.to_thread(
        _clear_hard_artist_recovery_sync, artist,
    )
    if cleared:
        logger.info(
            "Cleared hard-negative artist deboost for %r "
            "(user rated %.1f raw / %.1f stars) — %d rows updated",
            artist, rating, rating / 2.0, cleared,
        )


async def handle_soft_negative_sweep() -> int:
    """SUGG-08 daily sweep — written for the no-arg APScheduler contract.

    Marks unrated tracks played from Suggestions 14+ days ago as
    ``NegativeSignal(signal_type='soft')``. Returns the count of new rows.
    """
    count = await asyncio.to_thread(_soft_negative_sweep_sync)
    logger.info("Soft-negative sweep wrote %d NegativeSignal rows", count)
    return count


async def run_phase_08_3_trim_suggestions_mirror_to_target() -> None:
    """QUICK FIX (260517-p2b) — lifespan one-shot. Gated by
    ``MigrationLog(phase_id='8.3-trim-suggestions-mirror-to-target')``.

    Trims any existing oversized SuggestionsMirror down to
    ``SUGGESTIONS_TARGET_SIZE`` on the next boot. The 260517-nkt discovery
    WRITE cap is forward-looking only; this migration cleans the carryover
    state once so ``maybe_schedule_refill``'s deficit gate can re-open and
    the rate-feedback loop unstalls on NAS installs that carried a 39-row
    mirror over from pre-260517-nkt unconstrained cron runs.

    Mirrors the shape of
    :func:`app.services.discovery_service.run_phase_08_2_discovery_dedupe_artist_name`
    — same gate pattern, same failure semantics (outer try/except leaves
    ``completed_at`` NULL on exception so the next restart retries).

    The Plex push has its OWN inner try/except so push failure does NOT
    block the success stamp (the DB trim is the loop-unstall win; Plex
    reconciles via the weekly prune job). NotFound is detected via the
    canonical idiom byte-equivalent to
    ``app/services/suggestions_service.py:1204-1211``.
    """
    existing = await asyncio.to_thread(
        _read_migration_log_sync, PHASE_08_3_MIGRATION_ID,
    )
    if existing is not None and existing.completed_at is not None:
        logger.info(
            "Phase 8.3 mirror-trim migration already complete "
            "(completed_at=%s); skipping.",
            existing.completed_at,
        )
        return

    # In-flight marker — outer except leaves this NULL → retry next boot.
    await asyncio.to_thread(
        _upsert_migration_log_sync, PHASE_08_3_MIGRATION_ID, None,
    )

    try:
        current = await asyncio.to_thread(_count_mirror_rows_sync)
        evict_count = max(0, current - SUGGESTIONS_TARGET_SIZE)

        if evict_count == 0:
            logger.info(
                "Phase 8.3 mirror-trim migration: mirror already at or "
                "below target (count=%d, target=%d)",
                current, SUGGESTIONS_TARGET_SIZE,
            )
            evicted_keys: list[str] = []
            plex_removed = 0
        else:
            evicted_keys = await asyncio.to_thread(
                _evict_oldest_mirror_rows_sync, evict_count,
            )

            # Plex push — best effort, own try/except so failure here does
            # NOT block the success stamp below. The DB trim is the actual
            # loop-unstall win; Plex reconciles via the weekly prune job.
            mp = await asyncio.to_thread(
                _find_suggestions_managed_playlist_sync,
            )
            if mp is None:
                logger.warning(
                    "Phase 8.3: no ManagedPlaylist(kind=suggestions) row; "
                    "DB trim committed, Plex sync deferred to weekly prune"
                )
                plex_removed = 0
            elif not mp.plex_rating_key:
                logger.warning(
                    "Phase 8.3: deferred playlist (no plex_rating_key yet); "
                    "DB trim committed, Plex push skipped"
                )
                plex_removed = 0
            else:
                plex_url, plex_token = await asyncio.to_thread(
                    _read_plex_creds_sync,
                )
                try:
                    plex_removed = await remove_tracks_from_suggestions_playlist(
                        plex_url, plex_token, mp.plex_rating_key, evicted_keys,
                    )
                except Exception as exc:
                    # NotFound canonical idiom — byte-equivalent to
                    # app/services/suggestions_service.py:1204-1211.
                    err_str = (type(exc).__name__ + " " + str(exc)).lower()
                    from plexapi import exceptions as _plexex
                    is_not_found = (
                        isinstance(exc, _plexex.NotFound)
                        or "notfound" in err_str
                        or "not found" in err_str
                        or "404" in err_str
                    )
                    if is_not_found:
                        logger.warning(
                            "Phase 8.3: Plex playlist rk=%s NotFound during "
                            "trim; DB state authoritative",
                            mp.plex_rating_key,
                        )
                    else:
                        logger.exception(
                            "Phase 8.3 Plex remove failed; DB state "
                            "authoritative"
                        )
                    plex_removed = 0
    except Exception:
        # Trim itself failed — leave completed_at NULL so next boot retries.
        logger.exception(
            "Phase 8.3 mirror-trim migration failed; "
            "will retry on next boot"
        )
        return

    await asyncio.to_thread(
        _upsert_migration_log_sync,
        PHASE_08_3_MIGRATION_ID,
        datetime.now(timezone.utc).isoformat(),
    )
    logger.info(
        "Phase 8.3 mirror-trim migration complete: evicted %d rows "
        "(mirror_size %d → %d, plex_removed=%d)",
        evict_count, current, current - evict_count, plex_removed,
    )


# ---------------------------------------------------------------------------
# Phase 10 SUGG-17 / SUGG-18 — rated-song eviction + one-shot song dedupe.
#
# Song identity is app.services.song_key.song_key (D-06); matching runs in
# Python, never via SQL lower() (D-07).
# ---------------------------------------------------------------------------


def _read_song_key_for_rating_key_sync(
    plex_rating_key: str,
) -> Optional[Tuple[str, str]]:
    """Song key of the track with ``plex_rating_key``; None if unknown."""
    with Session(get_engine()) as session:
        row = session.execute(
            text("SELECT artist, title FROM track WHERE plex_rating_key = :rk"),
            {"rk": plex_rating_key},
        ).first()
    if row is None:
        return None
    return song_key(row[0], row[1])


def _read_mirror_rows_with_song_sync(session) -> list:
    """(sm.id, plex_rating_key, artist, title) for every mirror row, oldest
    first by ``(added_at, id)``. Caller owns the session.

    Phase 11 (D-10): rediscovery rows are rated by design and are never
    returned here, so neither the rating hook
    (:func:`_delete_mirror_rows_for_song_sync`) nor the Phase 10 one-shot
    song dedupe (:func:`_delete_mirror_song_violations_sync`) evicts them.
    Legacy NULL-source rows are treated as unrated-sourced (still evicted).
    """
    return session.execute(
        text(
            "SELECT sm.id, t.plex_rating_key, t.artist, t.title "
            "FROM suggestionsmirror sm JOIN track t ON t.id = sm.track_id "
            "WHERE COALESCE(sm.source, '') != 'rediscovery' "
            "ORDER BY sm.added_at ASC, sm.id ASC"
        )
    ).all()


def _delete_mirror_ids_sync(session, ids: List[int]) -> None:
    """Delete SuggestionsMirror rows by id (bound params, one per row)."""
    for row_id in ids:
        session.execute(
            text("DELETE FROM suggestionsmirror WHERE id = :id"),
            {"id": row_id},
        )


def _delete_mirror_rows_for_song_sync(target_key: Tuple[str, str]) -> List[str]:
    """Delete every mirror row whose song key == ``target_key`` (any album,
    including the rated track itself). Returns their plex_rating_keys."""
    with Session(get_engine()) as session:
        rows = _read_mirror_rows_with_song_sync(session)
        matched = [
            (row_id, rk) for row_id, rk, artist, title in rows
            if song_key(artist, title) == target_key
        ]
        if not matched:
            return []
        _delete_mirror_ids_sync(session, [row_id for row_id, _ in matched])
        session.commit()
    return [rk for _, rk in matched]


def _delete_mirror_song_violations_sync() -> Tuple[List[str], int, int]:
    """D-11 — remove mirror rows whose song is rated anywhere, and duplicate
    song copies (oldest ``(added_at, id)`` kept). Returns
    ``(removed_rating_keys, rated_count, dup_count)``."""
    rated_keys = read_rated_song_keys_sync()
    with Session(get_engine()) as session:
        rows = _read_mirror_rows_with_song_sync(session)
        seen: set = set()
        remove_ids: List[int] = []
        removed_keys: List[str] = []
        rated_count = 0
        dup_count = 0
        for row_id, rk, artist, title in rows:
            key = song_key(artist, title)
            if key in rated_keys:
                rated_count += 1
            elif key in seen:
                dup_count += 1
            else:
                seen.add(key)
                continue
            remove_ids.append(row_id)
            removed_keys.append(rk)
        if remove_ids:
            _delete_mirror_ids_sync(session, remove_ids)
            session.commit()
    return removed_keys, rated_count, dup_count


async def _push_removals_to_suggestions_plex(
    rating_keys: List[str], context: str,
) -> int:
    """Best-effort removal of ``rating_keys`` from the managed Suggestions
    Plex playlist. NEVER raises — DB state is authoritative and the weekly
    prune reconciles Plex. Returns the playlist size after removal, or 0
    when skipped / failed. The Plex token is never logged."""
    if not rating_keys:
        return 0
    try:
        mp = await asyncio.to_thread(_find_suggestions_managed_playlist_sync)
        if mp is None or not mp.plex_rating_key:
            logger.warning(
                "Suggestions %s: no materialized Suggestions playlist; "
                "removed %d rows from DB only, Plex push skipped",
                context, len(rating_keys),
            )
            return 0
        plex_url, plex_token = await asyncio.to_thread(_read_plex_creds_sync)
        return await remove_tracks_from_suggestions_playlist(
            plex_url, plex_token, mp.plex_rating_key, rating_keys,
        )
    except Exception as exc:
        # NotFound canonical idiom — same as the Phase 8.3 migration.
        err_str = (type(exc).__name__ + " " + str(exc)).lower()
        try:
            from plexapi import exceptions as _plexex
            is_plex_not_found = isinstance(exc, _plexex.NotFound)
        except Exception:  # pragma: no cover - plexapi always installed
            is_plex_not_found = False
        is_not_found = (
            is_plex_not_found
            or "notfound" in err_str
            or "not found" in err_str
            or "404" in err_str
        )
        if is_not_found:
            logger.warning(
                "Suggestions %s: Plex playlist NotFound while removing %d "
                "tracks; DB state authoritative",
                context, len(rating_keys),
            )
        else:
            logger.exception(
                "Suggestions %s: Plex remove of %d tracks failed; DB state "
                "authoritative",
                context, len(rating_keys),
            )
        return 0


async def remove_rated_song_from_queue(plex_rating_key: str) -> int:
    """Phase 10 SUGG-17 / D-10 — the user rated ``plex_rating_key``: evict
    every queued copy of that song (any album, including the rated track
    itself) from SuggestionsMirror and the Suggestions Plex playlist, then
    refill via the deficit gate. Returns the number of rows removed."""
    if not plex_rating_key:
        return 0
    key = await asyncio.to_thread(
        _read_song_key_for_rating_key_sync, plex_rating_key,
    )
    if key is None:
        return 0
    removed = await asyncio.to_thread(_delete_mirror_rows_for_song_sync, key)
    if not removed:
        return 0
    await _push_removals_to_suggestions_plex(removed, "rating-hook")
    await maybe_schedule_refill()
    logger.info(
        "Rated rk=%s: removed %d queued copies of the song from Suggestions",
        plex_rating_key, len(removed),
    )
    return len(removed)


async def run_phase_10_suggestions_song_dedupe() -> None:
    """Phase 10 SUGG-18 / D-11 — lifespan one-shot. Gated by
    ``MigrationLog(phase_id='10-suggestions-song-dedupe')``.

    Removes queued rows whose song is rated on any album and duplicate song
    copies (keeps the oldest). Same shape as
    :func:`run_phase_08_3_trim_suggestions_mirror_to_target`: a DB failure
    leaves ``completed_at`` NULL so the next boot retries; the Plex push is
    best-effort and never blocks the success stamp. No refill here — the
    next play / weekly tick refills via the deficit gate.
    """
    existing = await asyncio.to_thread(
        _read_migration_log_sync, PHASE_10_SONG_DEDUPE_MIGRATION_ID,
    )
    if existing is not None and existing.completed_at is not None:
        logger.info(
            "Phase 10 song-dedupe migration already complete "
            "(completed_at=%s); skipping.",
            existing.completed_at,
        )
        return

    try:
        # In-flight marker — inside the try so a DB error here can never
        # abort app startup (review WR-03); completed_at stays NULL → retry.
        await asyncio.to_thread(
            _upsert_migration_log_sync, PHASE_10_SONG_DEDUPE_MIGRATION_ID, None,
        )
        removed, rated_n, dup_n = await asyncio.to_thread(
            _delete_mirror_song_violations_sync,
        )
        # Cannot raise — Plex failure never blocks the stamp.
        plex_removed = await _push_removals_to_suggestions_plex(
            removed, "phase-10-dedupe",
        )
    except Exception:
        logger.exception(
            "Phase 10 song-dedupe migration failed; will retry on next boot"
        )
        return

    await asyncio.to_thread(
        _upsert_migration_log_sync,
        PHASE_10_SONG_DEDUPE_MIGRATION_ID,
        datetime.now(timezone.utc).isoformat(),
    )
    logger.info(
        "Phase 10 song-dedupe migration complete: removed %d rated-song "
        "rows, %d duplicate copies (plex_size_after=%d)",
        rated_n, dup_n, plex_removed,
    )


# ---------------------------------------------------------------------------
# 261128-ee3 — weekly expiry of stale, unplayed suggestions.
#
# The mirror only drained on play, so a suggestion the user skipped sat in
# the queue forever and the weekly prune (Plex − mirror) had nothing to
# remove. Expiry gives every pick a shelf life; the weekly tick then
# refills fresh picks and prunes Plex down to the new mirror.
# ---------------------------------------------------------------------------


def _expire_stale_mirror_rows_sync(max_age_days: int) -> list[str]:
    """Delete mirror rows added more than ``max_age_days`` ago; return their
    plex_rating_keys. ``added_at`` is ISO-8601 UTC so string comparison is
    chronological (same invariant as ``_evict_oldest_mirror_rows_sync``).
    """
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=max_age_days)
    ).isoformat()
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                """
                SELECT t.plex_rating_key FROM suggestionsmirror sm
                JOIN track t ON t.id = sm.track_id
                WHERE sm.added_at < :cutoff
                """
            ),
            {"cutoff": cutoff},
        ).all()
        session.execute(
            text("DELETE FROM suggestionsmirror WHERE added_at < :cutoff"),
            {"cutoff": cutoff},
        )
        session.commit()
        return [str(r[0]) for r in rows if r[0] is not None]


async def expire_and_refresh_suggestions(
    max_age_days: int = SUGGESTIONS_MAX_AGE_DAYS,
) -> Tuple[int, int]:
    """Expire unplayed picks older than ``max_age_days`` and refill the
    mirror with fresh picks (which ``refill_mirror_sql`` pushes to Plex).
    Plex-side removal of the expired tracks is left to the prune step that
    runs right after this in the weekly tick.

    Returns ``(expired_count, picks_made)``.
    """
    expired = await asyncio.to_thread(
        _expire_stale_mirror_rows_sync, max_age_days,
    )
    result = await refill_mirror_sql()
    logger.info(
        "expire_and_refresh_suggestions: expired %d stale picks "
        "(> %d days), refilled %d.",
        len(expired), max_age_days, result.picks_made,
    )
    return len(expired), result.picks_made
