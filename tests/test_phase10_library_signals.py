"""Phase 10 Plan 01 — library signals (SYNC-05 / SYNC-06 / SYNC-07).

Covers:
- Track.rating_count / skip_count / artist_popularity_rank columns + migration
- plex_client._map_track mapping of Plex ratingCount / skipCount
- sync_service._upsert_tracks_sync refresh of the signals on new AND existing rows
"""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, SQLModel, select

from app.models.track import Track


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def signals_db(test_engine):
    """Create every registered table on the shared tmp DB (get_engine() points
    at the same file via the autouse tmp_data_dir fixture)."""
    from app.database import init_db

    init_db()
    yield test_engine
    SQLModel.metadata.drop_all(test_engine)


def _td(key="1", title="Song", artist="Artist", **extra):
    d = {
        "plex_rating_key": key,
        "title": title,
        "artist": artist,
        "album": "Album",
        "genre": "Rock",
        "year": 2020,
        "duration_ms": 240000,
        "added_at": "2024-01-15T12:00:00",
        "updated_at": "2024-01-15T12:00:00",
    }
    d.update(extra)
    return d


def _get_track(key):
    from app.database import get_engine

    with Session(get_engine()) as session:
        return session.exec(select(Track).where(Track.plex_rating_key == key)).one()


def _plex_track_base(**attrs):
    base = dict(
        ratingKey=42,
        title="Yellow",
        grandparentTitle="Coldplay",
        parentTitle="Parachutes",
        genres=[],
        year=2000,
        duration=266000,
        addedAt=None,
        updatedAt=None,
        media=[],
    )
    base.update(attrs)
    return base


# ---------------------------------------------------------------------------
# SYNC-05: mapping
# ---------------------------------------------------------------------------


class TestMapTrackSignals:
    def test_maps_rating_count_and_skip_count(self):
        from app.services.plex_client import _map_track

        t = MagicMock()
        for k, v in _plex_track_base(ratingCount=1234, skipCount=3).items():
            setattr(t, k, v)
        t.userRating = None
        t.lastViewedAt = None
        t.viewCount = 5

        d = _map_track(t)
        assert d["rating_count"] == 1234
        assert d["skip_count"] == 3

    def test_missing_attributes_map_to_none(self):
        from app.services.plex_client import _map_track

        t = SimpleNamespace(**_plex_track_base())
        d = _map_track(t)
        assert d["rating_count"] is None
        assert d["skip_count"] is None


# ---------------------------------------------------------------------------
# SYNC-05 / SYNC-06: upsert
# ---------------------------------------------------------------------------


class TestUpsertSignals:
    def test_new_row_persists_signals(self, signals_db):
        from app.services.sync_service import _upsert_tracks_sync

        _upsert_tracks_sync([_td(key="n1", rating_count=500, skip_count=2, view_count=3)])
        t = _get_track("n1")
        assert t.rating_count == 500
        assert t.skip_count == 2
        assert t.view_count == 3

    def test_existing_row_refreshes_signals(self, signals_db):
        from app.services.sync_service import _upsert_tracks_sync

        _upsert_tracks_sync([_td(key="e1", rating_count=None, skip_count=None, view_count=0)])
        t = _get_track("e1")
        assert t.rating_count is None
        assert t.skip_count is None
        assert t.view_count == 0

        _upsert_tracks_sync([_td(key="e1", rating_count=900, skip_count=4, view_count=7)])
        t = _get_track("e1")
        assert t.rating_count == 900
        assert t.skip_count == 4
        assert t.view_count == 7

    def test_legacy_dict_shape_does_not_overwrite(self, signals_db):
        from app.services.sync_service import _upsert_tracks_sync

        _upsert_tracks_sync([_td(key="l1", rating_count=321, skip_count=1, view_count=9)])
        # Legacy shape: none of the signal keys present.
        _upsert_tracks_sync([_td(key="l1", title="Renamed")])
        t = _get_track("l1")
        assert t.title == "Renamed"
        assert t.rating_count == 321
        assert t.skip_count == 1
        assert t.view_count == 9


# ---------------------------------------------------------------------------
# SYNC-05: migration
# ---------------------------------------------------------------------------


class TestMigrationAddsColumns:
    def test_legacy_track_table_gains_columns_idempotently(self, signals_db):
        from app.database import _migrate_add_columns

        db_path = str(signals_db.url).replace("sqlite:///", "")
        conn = sqlite3.connect(db_path)
        try:
            # Replace track with a minimal legacy schema (pre-Phase 10).
            conn.execute("DROP TABLE track")
            conn.execute(
                "CREATE TABLE track (id INTEGER PRIMARY KEY, "
                "plex_rating_key TEXT, title TEXT, artist TEXT)"
            )
            conn.execute(
                "INSERT INTO track (plex_rating_key, title, artist) "
                "VALUES ('k1', 'Keep Me', 'Artist')"
            )
            conn.commit()
        finally:
            conn.close()

        _migrate_add_columns(signals_db)
        _migrate_add_columns(signals_db)  # idempotent

        conn = sqlite3.connect(db_path)
        try:
            cols = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(track)")}
            for name in ("rating_count", "skip_count", "artist_popularity_rank"):
                assert name in cols, f"{name} missing after migration"
                assert cols[name].upper() == "INTEGER"
            row = conn.execute(
                "SELECT title, rating_count, skip_count, artist_popularity_rank "
                "FROM track WHERE plex_rating_key = 'k1'"
            ).fetchone()
            assert row == ("Keep Me", None, None, None)
        finally:
            conn.close()
