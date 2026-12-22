"""Event-bus consumer: dispatch + INSERT OR IGNORE dedupe + per-type handlers.

Architecture (D-06, D-07, D-09):
- `dispatch_event(event)` is the single entry called by `event_bus._dispatch_loop`.
- It computes a SHA-256 dedupe_key, INSERTs an EventLog row via INSERT OR IGNORE
  (atomic dedupe — Pitfall 1), then routes to the typed handler.
- Each handler runs DB / PlexAPI work via asyncio.to_thread (D-09 / EVT-06).

Phase 5 scope:
- handle_rating_changed: full implementation (RATE-03).
- handle_track_played / handle_library_added / handle_webhook_test: stubs that
  log only. Plan 02 will implement track_played; library_added stays a logging
  stub through Phase 8; webhook_test surfaces via webhook_test_state.

Dispatch uses `if/elif` on `event.type` rather than `match` (Python 3.10+
structural pattern matching). Both forms are functionally equivalent for the
discriminator-only routing used here; `if/elif` keeps the file parseable on
older Python interpreters used by some local development setups.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import text
from sqlmodel import Session, select

from app.database import get_engine
from app.models.events import (
    BaseEvent,
    LibraryAddedEvent,
    RatingChangedEvent,
    TrackPlayedEvent,
    WebhookTestEvent,
)
from app.models.track import Track

logger = logging.getLogger(__name__)


# -----------------------------------------------------------------------------
# Dedupe key
# -----------------------------------------------------------------------------

def _compute_dedupe_key(
    event_type: str,
    rating_key: Optional[str],
    user_rating: Optional[float],
    received_at_epoch: float,
) -> str:
    """SHA-256 of (event_type | ratingKey | user_rating | 5s_bucket).

    The 5-second bucket means duplicate webhook+poll events for the same logical
    state change land on the same key (Pitfall 1). UNIQUE constraint at the DB
    layer ensures only one persists.
    """
    bucket = int(received_at_epoch // 5)
    rating_repr = "_" if user_rating is None else str(user_rating)
    seed = f"{event_type}|{rating_key or '_'}|{rating_repr}|{bucket}"
    return hashlib.sha256(seed.encode()).hexdigest()


# -----------------------------------------------------------------------------
# DB helpers — all suffixed _sync; called via asyncio.to_thread (D-09 / EVT-06)
# -----------------------------------------------------------------------------

def _insert_event_log_sync(
    source: str,
    event_type: str,
    rating_key: Optional[str],
    dedupe_key: str,
    received_at: str,
    raw_payload: Optional[str],
) -> int:
    """INSERT OR IGNORE; returns 1 on insert, 0 on duplicate (silent dedupe)."""
    with Session(get_engine()) as session:
        result = session.execute(
            text(
                """
                INSERT OR IGNORE INTO eventlog
                    (source, event_type, plex_rating_key, dedupe_key, received_at, raw_payload)
                VALUES (:s, :t, :rk, :dk, :ra, :rp)
                """
            ),
            {
                "s": source,
                "t": event_type,
                "rk": rating_key,
                "dk": dedupe_key,
                "ra": received_at,
                "rp": raw_payload,
            },
        )
        session.commit()
        return result.rowcount or 0


def _mark_event_processed_sync(dedupe_key: str, error: Optional[str] = None) -> None:
    """Set processed_at + handler_error on the EventLog row matching dedupe_key."""
    with Session(get_engine()) as session:
        session.execute(
            text(
                "UPDATE eventlog SET processed_at = :pa, handler_error = :err "
                "WHERE dedupe_key = :dk"
            ),
            {
                "pa": datetime.now(timezone.utc).isoformat(),
                "err": error,
                "dk": dedupe_key,
            },
        )
        session.commit()


def _update_track_rating_sync(
    rating_key: str,
    new_rating: Optional[float],
    rating_changed_at: str,
) -> None:
    """RATE-03: persist Track.user_rating + rating_changed_at."""
    with Session(get_engine()) as session:
        statement = select(Track).where(Track.plex_rating_key == rating_key)
        track = session.exec(statement).first()
        if track is None:
            logger.info(
                "RatingChanged for unknown ratingKey=%s; ignoring", rating_key
            )
            return
        track.user_rating = new_rating  # raw 0-10; Pitfall 2
        track.rating_changed_at = rating_changed_at
        session.add(track)
        session.commit()


def normalize_last_viewed_at(value: Optional[str]) -> Optional[str]:
    """Return ``last_viewed_at`` as an ISO-8601 UTC string.

    Plex webhooks send ``lastViewedAt`` as epoch seconds; the poll path
    already stores ISO. Mixed formats break every text comparison against an
    ISO cutoff ("1766..." < "2026-..." is always true) — Phase 11 review
    CR-01 (rediscovery + soft-negative sweep). Non-numeric values pass
    through unchanged.
    """
    if value is None:
        return None
    text_value = str(value).strip()
    if text_value.isdigit():
        return datetime.fromtimestamp(
            int(text_value), tz=timezone.utc
        ).isoformat()
    return text_value


def _update_track_play_sync(rating_key: str, last_viewed_at: str) -> None:
    """Phase 5 Plan 02 / RATE-04: increment view_count, set last_viewed_at."""
    with Session(get_engine()) as session:
        statement = select(Track).where(Track.plex_rating_key == rating_key)
        track = session.exec(statement).first()
        if track is None:
            logger.info(
                "TrackPlayed for unknown ratingKey=%s; ignoring", rating_key
            )
            return
        track.view_count = (track.view_count or 0) + 1
        track.last_viewed_at = normalize_last_viewed_at(last_viewed_at)
        session.add(track)
        session.commit()


# -----------------------------------------------------------------------------
# Per-type handlers — all async, all touching DB via asyncio.to_thread.
# -----------------------------------------------------------------------------

async def handle_rating_changed(event: RatingChangedEvent) -> None:
    """RATE-03: update Track.user_rating + rating_changed_at; D-18: maybe recompute taste profile."""
    if event.plex_rating_key is None:
        logger.warning("RatingChangedEvent without ratingKey; skipping")
        return
    await asyncio.to_thread(
        _update_track_rating_sync,
        event.plex_rating_key,
        event.new_rating,
        datetime.now(timezone.utc).isoformat(),
    )
    # Phase 5 D-18: Trigger taste profile recompute if rated set changed by >=10%.
    # Lazy import avoids a circular-dep risk via anthropic_client → settings_service → ...
    # Best-effort: never let recompute failure break the rating-update path.
    try:
        from app.services.taste_profile_service import (
            maybe_recompute_after_rating_change,
        )

        await maybe_recompute_after_rating_change()
    except Exception:
        logger.exception(
            "Taste profile recompute hook failed; rating update succeeded"
        )

    # Phase 6 D-15 / D-18: Slot the track into matching vibes (or unslot if
    # the rating was cleared). Best-effort second hook — runs AFTER the
    # taste-profile recompute so the LLM-driven re-cluster path (Plan 04)
    # sees a current taste profile when it fires. Lazy import mirrors the
    # taste-profile recompute hook above (avoids circular-dep risk).
    try:
        from app.services.vibe_service import slot_track, unslot_track

        if event.new_rating is None or event.new_rating == 0:
            await unslot_track(event.plex_rating_key)
        else:
            await slot_track(event.plex_rating_key)
    except Exception:
        logger.exception(
            "Vibe slot-in hook failed; rating update succeeded"
        )

    # Phase 7 (D-13) — clear hard-negative artist deboost on 3+ star rates.
    # Best-effort: re-import on every call so tests can monkeypatch
    # ``suggestions_service.handle_artist_rating_recovery`` via attribute
    # assignment.
    try:
        if event.new_rating is not None and event.new_rating >= 6.0:
            from app.services import suggestions_service
            from app.models.track import Track

            def _read_artist_sync() -> Optional[str]:
                with Session(get_engine()) as s:
                    t = s.exec(
                        select(Track).where(
                            Track.plex_rating_key == event.plex_rating_key
                        )
                    ).first()
                    return t.artist if t is not None else None

            artist = await asyncio.to_thread(_read_artist_sync)
            if artist:
                await suggestions_service.handle_artist_rating_recovery(
                    artist, event.new_rating,
                )
    except Exception:
        logger.exception(
            "Artist hard-negative recovery hook failed; rating update succeeded"
        )

    # Phase 10 SUGG-17 / D-10 — evict every queued copy of the rated song
    # (any album, incl. the rated track itself) from Suggestions, then refill.
    # Best-effort; all Plex work lives in suggestions_service. Re-imported on
    # every call so tests can monkeypatch via module attribute.
    try:
        if event.new_rating is not None and event.new_rating > 0:
            from app.services import suggestions_service

            await suggestions_service.remove_rated_song_from_queue(
                event.plex_rating_key,
            )
    except Exception:
        logger.exception(
            "Suggestions rated-song cleanup hook failed; rating update succeeded"
        )


async def handle_track_played(event: TrackPlayedEvent) -> None:
    """RATE-04 (Phase 5): increment Track.view_count + update Track.last_viewed_at.
    SUGG-03 (Phase 7): if the played track is in SuggestionsMirror, drain it
    and schedule a refill via the threshold gate.

    Reads the lastViewedAt timestamp from the event payload itself rather than
    re-fetching from Plex (Pitfall 7) — webhook delivers a snapshot we trust.
    """
    if event.plex_rating_key is None:
        logger.warning("TrackPlayedEvent without ratingKey; skipping")
        return
    await asyncio.to_thread(
        _update_track_play_sync, event.plex_rating_key, event.last_viewed_at
    )

    # Phase 7 (SUGG-03) — best-effort drain hook. Mirrors the slot_track hook
    # on handle_rating_changed (Phase 6 D-15): lazy import to avoid
    # circular-dep risk via suggestions_service -> ... ; try/except so the
    # primary rating-update path stays robust even if the suggestions hot
    # path is temporarily wedged. Re-import on every call so tests can
    # monkeypatch ``suggestions_service.drain_track_from_mirror`` via
    # attribute assignment.
    try:
        from app.services import suggestions_service

        # CDL hotfix (260514): drop the `if removed:` gate. The original gate
        # caused a bootstrap deadlock — on a fresh deploy SuggestionsMirror is
        # empty, drain returns False, so refill never fired and the
        # Composer · Suggestions Plex playlist (created inside the Phase 7
        # LLM refill when mp.plex_rating_key == '') was never materialized.
        # The deficit check inside maybe_schedule_refill preserves the
        # steady-state "no churn" intent at the correct layer.
        #
        # Phase 7.1 (SUGG-12): maybe_schedule_refill now delegates to
        # refill_mirror_sql — pure SQL, free, no LLM tokens consumed per
        # play.
        await suggestions_service.drain_track_from_mirror(
            event.plex_rating_key
        )
        await suggestions_service.maybe_schedule_refill()
    except Exception:
        logger.exception(
            "Suggestions drain/refill hook failed; "
            "TrackPlayed view_count update succeeded"
        )

    # Phase 7.1 D-A3 — increment the discovery counter on every play.
    # Best-effort + lazy re-import on every call so tests can monkeypatch
    # ``suggestions_discovery.increment_plays_since_last_discovery`` via
    # attribute assignment. Failure here MUST NOT break the primary
    # rating-update path or the suggestions drain/refill above.
    try:
        from app.services import suggestions_discovery

        await suggestions_discovery.increment_plays_since_last_discovery()
    except Exception:
        logger.exception(
            "Discovery counter increment failed; "
            "primary TrackPlayed handlers succeeded"
        )


async def handle_library_added(event: LibraryAddedEvent) -> None:
    """Phase 5 logs only (Pitfall 8). Phase 8 will act on it (Lidarr enrichment etc.)."""
    logger.info(
        "LibraryAdded event received: ratingKey=%s sectionID=%s",
        event.plex_rating_key,
        event.library_section_id,
    )


async def handle_webhook_test(event: WebhookTestEvent) -> None:
    """Wizard test indicator reads from webhook_test_state. No DB work here."""
    logger.info("WebhookTest event received at %s", event.received_at)


# -----------------------------------------------------------------------------
# Dispatch entry point — called by event_bus._dispatch_loop.
# -----------------------------------------------------------------------------

async def dispatch_event(event: BaseEvent) -> None:
    """Single entry point: INSERT OR IGNORE dedupe, then route to handler.

    On dedupe drop, logs and returns silently. On handler error, records the
    error string on the EventLog row but does NOT raise (the dispatcher loop
    must keep running for subsequent events).
    """
    dedupe_key = _compute_dedupe_key(
        event.type,
        event.plex_rating_key,
        getattr(event, "new_rating", None),
        time.time(),
    )

    rowcount = await asyncio.to_thread(
        _insert_event_log_sync,
        event.source,
        event.type,
        event.plex_rating_key,
        dedupe_key,
        event.received_at,
        event.raw_payload,
    )
    if rowcount == 0:
        logger.debug(
            "Dedupe drop: %s key=%s...", event.type, dedupe_key[:12]
        )
        return

    # Match dispatch on event.type (equivalent to Python 3.10+ `match event.type`).
    handler_error: Optional[str] = None
    try:
        if event.type == "rating_changed":
            await handle_rating_changed(event)
        elif event.type == "track_played":
            await handle_track_played(event)
        elif event.type == "library_added":
            await handle_library_added(event)
        elif event.type == "webhook_test":
            await handle_webhook_test(event)
        else:
            logger.warning("Unhandled event type: %s", event.type)
    except Exception as exc:
        handler_error = f"{type(exc).__name__}: {exc}"[:500]
        logger.exception("Handler failed for %s", event.type)

    await asyncio.to_thread(_mark_event_processed_sync, dedupe_key, handler_error)
