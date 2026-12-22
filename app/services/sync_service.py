from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, Optional

from sqlmodel import Session, select

from app.database import get_engine
from app.models.track import SyncState, Track
from app.services.plex_client import get_library_tracks, get_tracks_since
from app.services.settings_service import get_decrypted_credential, get_setting

logger = logging.getLogger(__name__)


class SyncStateEnum(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class SyncStatus:
    state: SyncStateEnum = SyncStateEnum.IDLE
    total_tracks: int = 0
    synced_tracks: int = 0
    last_synced: Optional[str] = None
    error: Optional[str] = None


_sync_status = SyncStatus()


def get_sync_status() -> SyncStatus:
    """Return the current in-memory sync status."""
    return _sync_status


def _upsert_tracks_sync(track_dicts: list[dict]) -> None:
    """Upsert a batch of tracks into the database (synchronous, called via to_thread)."""
    engine = get_engine()
    with Session(engine) as session:
        now = datetime.now(timezone.utc).isoformat()
        for td in track_dicts:
            statement = select(Track).where(
                Track.plex_rating_key == td["plex_rating_key"]
            )
            existing = session.exec(statement).first()
            if existing:
                existing.title = td["title"]
                existing.artist = td["artist"]
                existing.album = td["album"]
                existing.genre = td["genre"]
                existing.year = td["year"]
                existing.duration_ms = td["duration_ms"]
                existing.added_at = td["added_at"]
                existing.updated_at = td["updated_at"]
                existing.synced_at = now
                if "file_path" in td:
                    existing.file_path = td["file_path"]
                # Phase 10 (SYNC-06, D-03): full sync refreshes library
                # signals on EXISTING rows. view_count is refreshed alongside
                # skip_count so the skip filter (skip_count >= view_count)
                # compares two values from the same Plex snapshot.
                # user_rating is deliberately NOT refreshed here — it is
                # owned by the event / rating-sync path.
                if "rating_count" in td:
                    existing.rating_count = td["rating_count"]
                if "skip_count" in td:
                    existing.skip_count = td["skip_count"]
                if "view_count" in td:
                    existing.view_count = td["view_count"] or 0
                session.add(existing)
            else:
                track = Track(
                    plex_rating_key=td["plex_rating_key"],
                    title=td["title"],
                    artist=td["artist"],
                    album=td["album"],
                    genre=td["genre"],
                    year=td["year"],
                    duration_ms=td["duration_ms"],
                    added_at=td["added_at"],
                    updated_at=td["updated_at"],
                    synced_at=now,
                    file_path=td.get("file_path"),
                    rating_count=td.get("rating_count"),
                    skip_count=td.get("skip_count"),
                    view_count=td.get("view_count", 0) or 0,
                )
                session.add(track)
        session.commit()


async def _upsert_tracks(track_dicts: list[dict]) -> None:
    """Upsert tracks in a background thread to avoid blocking the event loop."""
    await asyncio.to_thread(_upsert_tracks_sync, track_dicts)


def _update_sync_state_sync(total_tracks: int) -> None:
    """Update the SyncState record in the database (synchronous)."""
    engine = get_engine()
    with Session(engine) as session:
        now = datetime.now(timezone.utc).isoformat()
        statement = select(SyncState)
        state = session.exec(statement).first()
        if state:
            state.last_sync_completed = now
            state.total_tracks = total_tracks
            session.add(state)
        else:
            state = SyncState(
                last_sync_started=now,
                last_sync_completed=now,
                total_tracks=total_tracks,
            )
            session.add(state)
        session.commit()


def _composer_artist_key(artist: Optional[str]) -> str:
    """Normalized artist identity key for SQL partitioning.

    MUST stay identical to app.services.suggestions_service._artist_key
    (strip + casefold). Inlined rather than imported to keep sync_service
    free of a suggestions_service import. Python casefold() is used instead
    of SQLite lower(), which only folds ASCII.
    """
    return (artist or "").strip().casefold()


def _recompute_artist_popularity_rank_sync() -> Dict[str, int]:
    """Phase 10 (SYNC-07, D-04) — recompute Track.artist_popularity_rank.

    Rank = 1-based position of a track among ITS OWN ARTIST's tracks by
    rating_count DESC (ties -> id ASC). Never ranked globally. Tracks with
    NULL rating_count get NULL rank (stale ranks are reset).

    One window SELECT computes every rank; a single executemany UPDATE writes
    them back (no correlated subquery against the window — that re-evaluates
    per row on ~10k tracks). Returns signal-coverage counts for the post-sync
    log (D-05).
    """
    conn = get_engine().raw_connection()
    try:
        # SQLAlchemy wraps the sqlite3 connection; create_function lives on
        # the underlying DBAPI connection.
        dbapi_conn = getattr(conn, "dbapi_connection", None) or conn.connection
        dbapi_conn.create_function(
            "composer_artist_key", 1, _composer_artist_key, deterministic=True
        )
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ROW_NUMBER() OVER ("
            "PARTITION BY composer_artist_key(artist) "
            "ORDER BY rating_count DESC, id ASC) AS rnk, id, "
            "artist_popularity_rank "
            "FROM track WHERE rating_count IS NOT NULL"
        )
        # Only write ranks that changed — avoids rewriting ~10k rows under
        # the SQLite write lock on every sync (review WR-05).
        rows = [
            (int(r[0]), int(r[1])) for r in cursor.fetchall()
            if r[2] is None or int(r[2]) != int(r[0])
        ]
        cursor.executemany(
            "UPDATE track SET artist_popularity_rank = ? WHERE id = ?", rows
        )
        cursor.execute(
            "UPDATE track SET artist_popularity_rank = NULL "
            "WHERE rating_count IS NULL AND artist_popularity_rank IS NOT NULL"
        )
        conn.commit()

        cursor.execute(
            "SELECT "
            "SUM(CASE WHEN rating_count IS NOT NULL THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN skip_count IS NOT NULL THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN artist_popularity_rank IS NOT NULL THEN 1 ELSE 0 END), "
            "COUNT(*) "
            "FROM track"
        )
        rc_nonnull, sc_nonnull, ranked, total = cursor.fetchone()
        return {
            "rating_count_nonnull": int(rc_nonnull or 0),
            "skip_count_nonnull": int(sc_nonnull or 0),
            "ranked": int(ranked or 0),
            "total": int(total or 0),
        }
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _get_last_sync_completed_sync() -> Optional[str]:
    """Get last_sync_completed from SyncState table (synchronous)."""
    engine = get_engine()
    with Session(engine) as session:
        statement = select(SyncState)
        state = session.exec(statement).first()
        if state and state.last_sync_completed:
            return state.last_sync_completed
    return None


def _set_sync_started_sync() -> None:
    """Set last_sync_started in SyncState table (synchronous)."""
    engine = get_engine()
    with Session(engine) as session:
        now = datetime.now(timezone.utc).isoformat()
        statement = select(SyncState)
        state = session.exec(statement).first()
        if state:
            state.last_sync_started = now
            session.add(state)
        else:
            state = SyncState(last_sync_started=now)
            session.add(state)
        session.commit()


def _sanitize_error(error_msg: str, token: str) -> str:
    """Remove Plex token from error messages (T-02-02 mitigation)."""
    if token:
        error_msg = error_msg.replace(token, "[REDACTED]")
    return error_msg


async def run_sync() -> None:
    """Main sync entry point. Orchestrates full or delta sync with Plex.

    Prevents concurrent execution by checking _sync_status.state.
    Updates in-memory SyncStatus for UI progress tracking.
    """
    global _sync_status

    # T-02-03: Prevent concurrent sync execution
    if _sync_status.state == SyncStateEnum.RUNNING:
        return

    _sync_status = SyncStatus(state=SyncStateEnum.RUNNING)
    token = ""

    try:
        # Get Plex credentials from settings
        engine = get_engine()
        with Session(engine) as session:
            setting = get_setting(session, "plex")
            token = get_decrypted_credential(session, "plex") or ""
            if not setting or not token:
                _sync_status.state = SyncStateEnum.FAILED
                _sync_status.error = "Plex is not configured. Set up Plex in Settings first."
                return

            url = setting.url
            extra = setting.extra_config or {}
            library_id = extra.get("library_id", "")

        if not library_id:
            _sync_status.state = SyncStateEnum.FAILED
            _sync_status.error = "No Plex library selected. Re-configure Plex in Settings."
            return

        # Record sync start
        await asyncio.to_thread(_set_sync_started_sync)

        # Always do full paginated sync with upsert — safe and reliable.
        # Delta sync via Plex addedAt filter is unreliable (date-only granularity
        # means it re-fetches everything added the same day). Full sync with upsert
        # handles both new and existing tracks correctly.
        batch_size = 200
        offset = 0
        total = None

        while True:
            batch, batch_total = await get_library_tracks(
                url, token, library_id,
                container_start=offset,
                container_size=batch_size,
            )
            if total is None:
                total = batch_total
                _sync_status.total_tracks = total
                logger.info("Sync started: %d total tracks", total)

            await _upsert_tracks(batch)
            _sync_status.synced_tracks += len(batch)
            logger.info("Synced %d / %d tracks", _sync_status.synced_tracks, total)

            # Yield to event loop so status endpoint can respond
            await asyncio.sleep(0)

            if len(batch) < batch_size or offset + len(batch) >= total:
                break
            offset += batch_size

        now = datetime.now(timezone.utc).isoformat()
        _sync_status.state = SyncStateEnum.COMPLETED
        _sync_status.last_synced = now
        await asyncio.to_thread(_update_sync_state_sync, total or 0)

        # Phase 10 (SYNC-07, D-04/D-05) — recompute within-artist popularity
        # rank + log library-signal coverage. Best-effort: a failure here
        # must NEVER alter sync state or block the analysis trigger.
        try:
            stats = await asyncio.to_thread(_recompute_artist_popularity_rank_sync)
            logger.info(
                "Library signals after sync: rating_count non-null=%d "
                "skip_count non-null=%d ranked=%d / total=%d",
                stats["rating_count_nonnull"],
                stats["skip_count_nonnull"],
                stats["ranked"],
                stats["total"],
            )
        except Exception:
            logger.exception(
                "Artist popularity rank recompute failed; continuing."
            )

        # Phase 8 Plan 02 Task 4 — DiscoveryAdd lifecycle hook 1 (DISC-06).
        # Stamp composer_sync_seen_at on any DiscoveryAdd whose artist
        # now appears in composer.tracks via Track.plex_artist_mbid.
        # Best-effort: a hook failure must NEVER block the sync→analysis
        # chain.
        try:
            from app.services.discovery_service import (
                stamp_discovery_adds_composer_sync_seen,
            )
            await stamp_discovery_adds_composer_sync_seen()
        except Exception:
            logger.exception(
                "DiscoveryAdd hook 1 (composer_sync_seen) failed; continuing."
            )

        # D-01: Auto-trigger analysis of un-analyzed tracks after sync completes
        try:
            from app.services.analysis_service import trigger_post_sync_analysis
            await trigger_post_sync_analysis()
        except Exception as analysis_exc:
            logger.warning("Post-sync analysis trigger failed: %s", analysis_exc)

    except Exception as exc:
        _sync_status.state = SyncStateEnum.FAILED
        sanitized = _sanitize_error(str(exc), token)
        _sync_status.error = sanitized
        logger.exception("Sync failed")
        # Phase 8 D-E3 / DISC-08 — surface to /debug/events so silent
        # failures are observable. Best-effort: never let the event-log
        # write break the FAILED state transition (the in-memory status
        # update above is the primary user-facing signal).
        try:
            await _record_sync_failure_event(sanitized)
        except Exception:
            logger.exception("Failed to record sync_failed EventLog row")


async def _record_sync_failure_event(error_text: str) -> None:
    """Phase 8 DISC-08 — write a sync_failed EventLog row.

    Dedupe key uses the Phase 5 D-07 pattern (sha256 + 5-minute bucket) so a
    flapping failure from the same root cause doesn't spam the log but
    distinct failures over time are individually recorded. INSERT OR IGNORE
    on the UNIQUE(dedupe_key) constraint is race-free.
    """
    import hashlib

    from sqlalchemy.exc import IntegrityError as _SAIntegrityError
    from sqlite3 import IntegrityError as _SQLite3IntegrityError

    from app.models.event_log import EventLog

    now = datetime.now(timezone.utc)
    bucket = int(now.timestamp() // 300)
    dedupe = hashlib.sha256(
        f"sync_failed|{error_text[:200]}|{bucket}".encode()
    ).hexdigest()

    def _insert():
        with Session(get_engine()) as session:
            try:
                session.add(EventLog(
                    source="sync",
                    event_type="sync_failed",
                    plex_rating_key=None,
                    dedupe_key=dedupe,
                    received_at=now.isoformat(),
                    processed_at=now.isoformat(),
                    handler_error=error_text[:500],
                    raw_payload=None,
                ))
                session.commit()
            except (_SAIntegrityError, _SQLite3IntegrityError):
                session.rollback()  # dedupe collision within bucket — expected

    await asyncio.to_thread(_insert)


def get_last_sync_info(session: Session) -> dict:
    """Query SyncState table and track count for UI display.

    Returns {"last_sync_completed": str|None, "total_tracks": int, "track_count": int}.
    """
    statement = select(SyncState)
    state = session.exec(statement).first()

    from sqlmodel import func
    track_count = session.exec(select(func.count()).select_from(Track)).one()

    return {
        "last_sync_completed": state.last_sync_completed if state else None,
        "total_tracks": state.total_tracks if state else 0,
        "track_count": track_count,
    }
