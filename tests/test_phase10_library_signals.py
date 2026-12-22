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


# ---------------------------------------------------------------------------
# SYNC-07: within-artist popularity rank
# ---------------------------------------------------------------------------


def _seed(rows):
    """rows: list of (artist, rating_count[, skip_count]) -> list of ids in order."""
    from app.database import get_engine

    ids = []
    with Session(get_engine()) as session:
        for i, row in enumerate(rows):
            artist, rc = row[0], row[1]
            sc = row[2] if len(row) > 2 else None
            t = Track(
                plex_rating_key="seed-%d" % i,
                title="T%d" % i,
                artist=artist,
                rating_count=rc,
                skip_count=sc,
            )
            session.add(t)
            session.flush()
            ids.append(t.id)
        session.commit()
    return ids


def _ranks(ids):
    from app.database import get_engine

    with Session(get_engine()) as session:
        by_id = {t.id: t.artist_popularity_rank for t in session.exec(select(Track)).all()}
    return [by_id[i] for i in ids]


class TestArtistPopularityRank:
    def test_ranks_are_per_artist(self, signals_db):
        from app.services.sync_service import _recompute_artist_popularity_rank_sync

        ids = _seed([
            ("Coldplay", 100), ("Coldplay", 900), ("Coldplay", 500),
            ("Small Band", 5), ("Small Band", 50),
        ])
        _recompute_artist_popularity_rank_sync()
        assert _ranks(ids) == [3, 1, 2, 2, 1]

    def test_artist_key_is_casefold_strip_normalized(self, signals_db):
        from app.services.sync_service import _recompute_artist_popularity_rank_sync

        ids = _seed([("Björk", 10), (" BJÖRK ", 20)])
        _recompute_artist_popularity_rank_sync()
        assert _ranks(ids) == [2, 1]

    def test_null_rating_count_gets_null_rank_and_stale_rank_reset(self, signals_db):
        from app.database import get_engine
        from app.services.sync_service import _recompute_artist_popularity_rank_sync

        ids = _seed([("A", 10), ("A", None), ("A", 30)])
        _recompute_artist_popularity_rank_sync()
        assert _ranks(ids) == [2, None, 1]

        # rating_count disappears on a later sync -> rank must reset to NULL.
        with Session(get_engine()) as session:
            t = session.get(Track, ids[2])
            t.rating_count = None
            session.add(t)
            session.commit()
        _recompute_artist_popularity_rank_sync()
        assert _ranks(ids) == [1, None, None]

    def test_ties_break_by_id_asc(self, signals_db):
        from app.services.sync_service import _recompute_artist_popularity_rank_sync

        ids = _seed([("Tie", 50), ("Tie", 50), ("Tie", 50)])
        _recompute_artist_popularity_rank_sync()
        assert _ranks(ids) == [1, 2, 3]

    def test_returns_signal_counts(self, signals_db):
        from app.services.sync_service import _recompute_artist_popularity_rank_sync

        _seed([("A", 10, 0), ("A", None, 2), ("B", 7, None), ("C", None, None)])
        stats = _recompute_artist_popularity_rank_sync()
        assert stats["rating_count_nonnull"] == 2
        assert stats["skip_count_nonnull"] == 2
        assert stats["ranked"] == 2

    def test_scale_matches_reference_ranking(self, signals_db):
        import random
        import time

        from app.services.sync_service import _recompute_artist_popularity_rank_sync

        rng = random.Random(1234)
        rows = []
        for i in range(3000):
            artist = "Artist %d" % rng.randrange(150)
            rc = None if rng.random() < 0.15 else rng.randrange(0, 500)
            rows.append((artist, rc))
        ids = _seed(rows)

        start = time.monotonic()
        _recompute_artist_popularity_rank_sync()
        elapsed = time.monotonic() - start
        assert elapsed < 5.0, "rank recompute took %.2fs" % elapsed

        # Pure-Python reference ranking.
        expected = {}
        groups = {}
        for tid, (artist, rc) in zip(ids, rows):
            if rc is None:
                expected[tid] = None
                continue
            groups.setdefault(artist.strip().casefold(), []).append((rc, tid))
        for members in groups.values():
            members.sort(key=lambda m: (-m[0], m[1]))
            for pos, (_, tid) in enumerate(members, start=1):
                expected[tid] = pos

        assert _ranks(ids) == [expected[i] for i in ids]


class TestRunSyncRankResilience:
    def test_rank_failure_does_not_break_sync_or_analysis(self, monkeypatch):
        from unittest.mock import AsyncMock, patch

        import app.services.sync_service as svc

        svc._sync_status = svc.SyncStatus()

        setting = MagicMock()
        setting.url = "http://plex:32400"
        setting.extra_config = {"library_id": "1"}

        def _boom():
            raise RuntimeError("rank exploded")

        trigger = AsyncMock()
        monkeypatch.setattr(svc, "_recompute_artist_popularity_rank_sync", _boom)

        async def _fake_tracks(*a, **kw):
            return ([_td(key="r1")], 1)

        with patch.object(svc, "get_setting", return_value=setting), \
                patch.object(svc, "get_decrypted_credential", return_value="tok"), \
                patch.object(svc, "_set_sync_started_sync"), \
                patch.object(svc, "_update_sync_state_sync"), \
                patch.object(svc, "_upsert_tracks_sync"), \
                patch.object(svc, "get_library_tracks", side_effect=_fake_tracks), \
                patch(
                    "app.services.discovery_service.stamp_discovery_adds_composer_sync_seen",
                    new=AsyncMock(),
                ), \
                patch(
                    "app.services.analysis_service.trigger_post_sync_analysis",
                    new=trigger,
                ):
            import asyncio

            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(svc.run_sync())
            finally:
                loop.close()

        status = svc.get_sync_status()
        assert status.state == svc.SyncStateEnum.COMPLETED
        assert trigger.await_count == 1
