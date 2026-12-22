"""Phase 10 Plan 02 Task 1 — shared song-key module (D-06 / D-07)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Generator

import pytest
from sqlmodel import Session, SQLModel


@pytest.fixture
def db(test_engine) -> Generator[Session, None, None]:
    from app.models.track import Track  # noqa: F401
    from app.models.vibe import Vibe  # noqa: F401
    from app.models.suggestions import SuggestionsMirror  # noqa: F401

    SQLModel.metadata.create_all(test_engine)
    with Session(test_engine) as session:
        yield session
    SQLModel.metadata.drop_all(test_engine)


def _track(session, rk, artist, title, user_rating=None):
    from app.models.track import Track

    t = Track(plex_rating_key=rk, artist=artist, title=title, user_rating=user_rating)
    session.add(t)
    session.commit()
    session.refresh(t)
    return t


def _mirror(session, track_id, position=0):
    from app.models.suggestions import SuggestionsMirror

    session.add(SuggestionsMirror(
        track_id=track_id,
        position=position,
        added_at=datetime.now(timezone.utc).isoformat(),
    ))
    session.commit()


class TestSongKey:
    def test_strip_and_case_insensitive(self):
        from app.services.song_key import song_key

        assert song_key("  Coldplay ", "Yellow ") == ("coldplay", "yellow")
        assert song_key("COLDPLAY", "yellow") == ("coldplay", "yellow")

    def test_none_safe(self):
        from app.services.song_key import song_key

        assert song_key(None, None) == ("", "")

    def test_casefold_not_lower(self):
        from app.services.song_key import song_key

        assert song_key("Straße", "x") == song_key("STRASSE", "x")


class TestReadRatedSongKeys:
    def test_only_positive_ratings(self, db):
        from app.services.song_key import read_rated_song_keys_sync

        _track(db, "1", "A", "Rated", user_rating=10.0)
        _track(db, "2", "B", "Zero", user_rating=0.0)
        _track(db, "3", "C", "Null", user_rating=None)
        _track(db, "4", " Björk ", "Jóga", user_rating=8.0)

        keys = read_rated_song_keys_sync()
        assert keys == {("a", "rated"), ("björk", "jóga")}

    def test_empty_library(self, db):
        from app.services.song_key import read_rated_song_keys_sync

        assert read_rated_song_keys_sync() == set()


class TestReadMirrorSongKeys:
    def test_returns_mirror_track_keys(self, db):
        from app.services.song_key import read_mirror_song_keys_sync

        t1 = _track(db, "1", "Air", "La Femme d'argent")
        t2 = _track(db, "2", "Coldplay", "Yellow")
        _track(db, "3", "Not", "Queued")
        _mirror(db, t1.id, 0)
        _mirror(db, t2.id, 1)

        assert read_mirror_song_keys_sync() == {
            ("air", "la femme d'argent"),
            ("coldplay", "yellow"),
        }

    def test_empty_mirror(self, db):
        from app.services.song_key import read_mirror_song_keys_sync

        _track(db, "1", "A", "B")
        assert read_mirror_song_keys_sync() == set()
