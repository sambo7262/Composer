"""Phase 10 — shared song identity (D-06 / D-07).

"Same song" = exact normalized ``(artist, title)``: each side is
``.strip().casefold()``. Vibe playlists (``vibe_service``) and Suggestions
(``suggestions_service`` / ``suggestions_discovery``) both use
:func:`song_key`, so they can never disagree on what counts as a duplicate.
Fuzzy "(Remastered)" / "(Live)" stripping is explicitly deferred.

D-07: SQLite's lowercasing differs from Python's casefold() on non-ASCII, so
rated-song exclusion runs in Python against sets loaded by the ``*_sync``
helpers below. Never normalize in SQL.

This module imports no other ``app.services`` modules, so any service can
import it without circular-import risk.
"""
from __future__ import annotations

from typing import Optional, Set, Tuple

from sqlalchemy import text
from sqlmodel import Session

from app.database import get_engine

SongKey = Tuple[str, str]


def song_key(artist: Optional[str], title: Optional[str]) -> SongKey:
    """Return the normalized (artist, title) identity of a song."""
    return ((artist or "").strip().casefold(), (title or "").strip().casefold())


def read_rated_song_keys_sync() -> Set[SongKey]:
    """Song keys of every track with ``user_rating > 0`` (any album)."""
    with Session(get_engine()) as session:
        rows = session.execute(
            text("SELECT artist, title FROM track WHERE user_rating > 0")
        ).all()
    return {song_key(artist, title) for artist, title in rows}


def read_mirror_song_keys_sync() -> Set[SongKey]:
    """Song keys of every track currently in ``SuggestionsMirror``."""
    with Session(get_engine()) as session:
        rows = session.execute(
            text(
                "SELECT t.artist, t.title FROM suggestionsmirror sm "
                "JOIN track t ON t.id = sm.track_id"
            )
        ).all()
    return {song_key(artist, title) for artist, title in rows}
