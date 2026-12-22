"""Phase 11 Plan 01 — share-based queue mix foundation.

D-01/D-02: SuggestionsMirror.source column, migration, and source tagging at
both mirror write sites.
D-03/D-04: share targets + pure allocator.
D-06/D-07/D-08: popular / rediscovery / new-arrival pool readers.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Generator

import pytest
from sqlalchemy import text
from sqlmodel import Session, SQLModel


@pytest.fixture
def db(test_engine) -> Generator[Session, None, None]:
    from app.models.settings import ServiceConfig  # noqa: F401
    from app.models.track import SyncState, Track  # noqa: F401
    from app.models.event_log import EventLog  # noqa: F401
    from app.models.llm_usage import LLMUsage  # noqa: F401
    from app.models.taste_profile import TasteProfile  # noqa: F401
    from app.models.vibe import (  # noqa: F401
        ManagedPlaylist,
        MigrationLog,
        SetupState,
        SlotInLog,
        TrackVibe,
        Vibe,
    )
    from app.models.suggestions import SuggestionsMirror  # noqa: F401

    SQLModel.metadata.create_all(test_engine)
    with Session(test_engine) as session:
        yield session
    SQLModel.metadata.drop_all(test_engine)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _vibe(session, name):
    from app.models.vibe import Vibe

    v = Vibe(
        name=name, description=name,
        spread_energy=0.1, spread_tempo=20.0,
        spread_danceability=0.1, spread_valence=0.1,
        centroid_energy=0.5, centroid_tempo=120.0,
        centroid_danceability=0.5, centroid_valence=0.5,
        created_at=_now(), is_active=True,
    )
    session.add(v)
    session.commit()
    session.refresh(v)
    return v


def _track(session, rk, artist, title, *, user_rating=None, features=True,
           skip_count=None, view_count=0, album="", added_at=None,
           last_viewed_at=None, artist_popularity_rank=None):
    from app.models.track import Track

    kw = {}
    if features:
        kw = dict(energy=0.5, tempo=120.0, danceability=0.5, valence=0.5)
    t = Track(
        plex_rating_key=rk, artist=artist, title=title, album=album,
        user_rating=user_rating, skip_count=skip_count,
        view_count=view_count, added_at=added_at,
        last_viewed_at=last_viewed_at,
        artist_popularity_rank=artist_popularity_rank, **kw,
    )
    session.add(t)
    session.commit()
    session.refresh(t)
    return t


def _mirror(session, track_id, position=0, source=None):
    from app.models.suggestions import SuggestionsMirror

    session.add(SuggestionsMirror(
        track_id=track_id, position=position, added_at=_now(), source=source,
    ))
    session.commit()


def _history(session, track_id, surfaced_at=None):
    from app.models.suggestions import SuggestionHistory

    session.add(SuggestionHistory(
        track_id=track_id, surfaced_at=surfaced_at or _now(), refill_id=1,
    ))
    session.commit()


def _negative(session, *, track_id=None, artist=None, signal_type="hard_track",
              recovery_pending=False):
    from app.models.suggestions import NegativeSignal

    session.add(NegativeSignal(
        track_id=track_id, artist=artist, signal_type=signal_type,
        recovery_pending=recovery_pending, created_at=_now(),
    ))
    session.commit()


def _mirror_rows(session):
    return {
        int(r[0]): {"source": r[1], "vibe_id": r[2], "score": r[3],
                    "rationale": r[4]}
        for r in session.execute(text(
            "SELECT track_id, source, vibe_id, score, rationale "
            "FROM suggestionsmirror"
        )).all()
    }


# ---------------------------------------------------------------------------
# Task 1 — migration + write-site tagging
# ---------------------------------------------------------------------------


class TestSourceMigration:
    def test_legacy_mirror_gains_source_column_idempotently(
        self, db, test_engine,
    ):
        from app.database import _migrate_add_columns

        db_path = str(test_engine.url).replace("sqlite:///", "")
        conn = sqlite3.connect(db_path)
        try:
            # Replace suggestionsmirror with the pre-Phase 11 schema.
            conn.execute("DROP TABLE suggestionsmirror")
            conn.execute(
                "CREATE TABLE suggestionsmirror (id INTEGER PRIMARY KEY, "
                "track_id INTEGER UNIQUE, position INTEGER, added_at TEXT, "
                "rationale TEXT, vibe_id INTEGER, score REAL)"
            )
            conn.execute(
                "INSERT INTO suggestionsmirror (track_id, position, added_at) "
                "VALUES (7, 0, '2026-12-01T00:00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        _migrate_add_columns(test_engine)
        _migrate_add_columns(test_engine)  # idempotent

        conn = sqlite3.connect(db_path)
        try:
            cols = {row[1] for row in conn.execute(
                "PRAGMA table_info(suggestionsmirror)"
            )}
            assert "source" in cols
            rows = conn.execute(
                "SELECT track_id, source FROM suggestionsmirror"
            ).fetchall()
            assert rows == [(7, None)]
        finally:
            conn.close()

    def test_model_has_source_field(self):
        from app.models.suggestions import SuggestionsMirror

        assert "source" in SuggestionsMirror.model_fields


class TestWriteSitesTagSource:
    def test_share_picks_write_their_source(self, db):
        from app.services.suggestions_service import (
            _write_sql_refill_results_sync,
        )

        t1 = _track(db, "p1", "A", "Pop")
        t2 = _track(db, "r1", "B", "Redisc", user_rating=10.0)
        t3 = _track(db, "n1", "C", "New")
        picks = [
            {"track_id": t1.id, "plex_rating_key": "p1", "source": "popular",
             "vibe_id": None, "distance": None,
             "rationale": "Popular unrated: #1 for A"},
            {"track_id": t2.id, "plex_rating_key": "r1",
             "source": "rediscovery", "vibe_id": None, "distance": None,
             "rationale": "Rediscovered favorite (last played never)"},
            {"track_id": t3.id, "plex_rating_key": "n1",
             "source": "new_arrival", "vibe_id": None, "distance": None,
             "rationale": "New arrival (added 2026-12-20)"},
        ]
        _write_sql_refill_results_sync(picks)

        rows = _mirror_rows(db)
        assert rows[t1.id]["source"] == "popular"
        assert rows[t2.id]["source"] == "rediscovery"
        assert rows[t3.id]["source"] == "new_arrival"
        for tid in (t1.id, t2.id, t3.id):
            assert rows[tid]["vibe_id"] is None
            assert rows[tid]["score"] is None
        assert rows[t1.id]["rationale"] == "Popular unrated: #1 for A"

    def test_legacy_pick_defaults_to_vibe_fit(self, db):
        from app.services.suggestions_service import (
            _write_sql_refill_results_sync,
        )

        v = _vibe(db, "Chill")
        t = _track(db, "v1", "A", "Fit")
        _write_sql_refill_results_sync([
            {"track_id": t.id, "plex_rating_key": "v1",
             "vibe_id": v.id, "distance": 0.1234},
        ])
        row = _mirror_rows(db)[t.id]
        assert row["source"] == "vibe_fit"
        assert row["vibe_id"] == v.id
        assert row["rationale"] == "Closest match for Chill (distance 0.123)"

    def test_vibe_reader_tags_vibe_fit(self, db):
        from app.services.suggestions_service import (
            _read_top_n_unrated_for_vibe_sync,
        )

        v = _vibe(db, "Chill")
        _track(db, "u1", "A", "Unrated")
        picks = _read_top_n_unrated_for_vibe_sync(v.id)
        assert picks
        assert all(p["source"] == "vibe_fit" for p in picks)

    def test_discovery_writer_tags_discovery(self, db):
        from app.services.suggestions_discovery import (
            _write_discovery_picks_sync,
        )

        t = _track(db, "d1", "A", "Disc")
        pick = SimpleNamespace(track_id=t.id, rationale="LLM taste fit")
        _write_discovery_picks_sync([pick], 10, 5, 0.01)
        row = _mirror_rows(db)[t.id]
        assert row["source"] == "discovery"
        assert row["vibe_id"] is None
        assert row["score"] is None


# ---------------------------------------------------------------------------
# Task 2 — share targets + allocator (pure)
# ---------------------------------------------------------------------------

FULL = {"vibe_fit": 24, "popular": 8, "rediscovery": 4, "new_arrival": 4}


class TestShareTargets:
    def test_targets_for_40(self):
        from app.services.suggestions_service import (
            SUGGESTIONS_TARGET_SIZE, share_targets,
        )

        assert share_targets() == FULL
        assert sum(share_targets().values()) == SUGGESTIONS_TARGET_SIZE

    def test_normalize_source(self):
        from app.services.suggestions_service import normalize_source

        assert normalize_source(None) == "vibe_fit"
        assert normalize_source("vibe_fit") == "vibe_fit"
        assert normalize_source("discovery") == "vibe_fit"
        assert normalize_source("popular") == "popular"
        assert normalize_source("rediscovery") == "rediscovery"
        assert normalize_source("new_arrival") == "new_arrival"
        assert normalize_source("bogus") == "vibe_fit"


class TestAllocateShareSlots:
    def _alloc(self, deficit, counts):
        from app.services.suggestions_service import allocate_share_slots

        return allocate_share_slots(deficit, counts)

    def test_empty_queue_gets_full_targets(self):
        assert self._alloc(40, {}) == FULL

    def test_vibe_fit_played_refills_vibe_fit(self):
        counts = dict(FULL, vibe_fit=23)
        assert self._alloc(1, counts) == {
            "vibe_fit": 1, "popular": 0, "rediscovery": 0, "new_arrival": 0,
        }

    def test_popular_played_refills_popular(self):
        assert self._alloc(1, dict(FULL, popular=7))["popular"] == 1

    def test_rediscovery_played_refills_rediscovery(self):
        assert self._alloc(1, dict(FULL, rediscovery=3))["rediscovery"] == 1

    def test_largest_want_first(self):
        out = self._alloc(
            3, {"vibe_fit": 30, "popular": 5, "rediscovery": 2,
                "new_arrival": 0},
        )
        assert out["new_arrival"] == 3
        assert sum(out.values()) == 3

    def test_tie_order(self):
        counts = dict(FULL, popular=7, new_arrival=3, rediscovery=3)
        assert self._alloc(1, counts)["popular"] == 1
        counts = dict(FULL, new_arrival=3, rediscovery=3)
        assert self._alloc(1, counts)["new_arrival"] == 1

    def test_zero_deficit_and_over_target(self):
        zeros = {"vibe_fit": 0, "popular": 0, "rediscovery": 0,
                 "new_arrival": 0}
        assert self._alloc(0, {}) == zeros
        assert self._alloc(-3, {}) == zeros
        out = self._alloc(2, {"popular": 20, "rediscovery": 9,
                              "new_arrival": 9})
        assert out == {"vibe_fit": 2, "popular": 0, "rediscovery": 0,
                       "new_arrival": 0}

    @pytest.mark.parametrize("deficit", [1, 3, 7, 16, 25, 40, 55])
    def test_total_and_ceiling_invariants(self, deficit):
        counts = {"vibe_fit": 10, "popular": 3, "rediscovery": 1,
                  "new_arrival": 4}
        out = self._alloc(deficit, counts)
        assert sum(out.values()) == deficit
        assert out["popular"] <= 5
        assert out["rediscovery"] <= 3
        assert out["new_arrival"] == 0
        assert all(v >= 0 for v in out.values())


# ---------------------------------------------------------------------------
# Task 2 — mirror counts + pool readers
# ---------------------------------------------------------------------------


class TestMirrorSourceCounts:
    def test_counts_fold_null_and_discovery(self, db):
        from app.services.suggestions_service import (
            _read_mirror_source_counts_sync,
        )

        sources = [None, "discovery", "vibe_fit", "popular", "popular",
                   "rediscovery"]
        for i, src in enumerate(sources):
            t = _track(db, f"m{i}", f"A{i}", f"T{i}")
            _mirror(db, t.id, position=i, source=src)
        assert _read_mirror_source_counts_sync() == {
            "vibe_fit": 3, "popular": 2, "rediscovery": 1, "new_arrival": 0,
        }

    def test_empty_mirror(self, db):
        from app.services.suggestions_service import (
            _read_mirror_source_counts_sync,
        )

        assert _read_mirror_source_counts_sync() == {
            "vibe_fit": 0, "popular": 0, "rediscovery": 0, "new_arrival": 0,
        }


def _ids(picks):
    return [p["track_id"] for p in picks]


class TestPopularPool:
    def test_filters_and_order(self, db):
        from app.services.suggestions_service import (
            _read_popular_unrated_pool_sync,
        )

        r2 = _track(db, "r2", "A", "Second", artist_popularity_rank=2)
        r1 = _track(db, "r1", "B", "First", artist_popularity_rank=1)
        r3 = _track(db, "r3", "C", "Third", artist_popularity_rank=3,
                    features=False)
        rank4 = _track(db, "x1", "D", "Rank4", artist_popularity_rank=4)
        no_rank = _track(db, "x2", "E", "NoRank")
        rated = _track(db, "x3", "F", "Rated", user_rating=10.0,
                       artist_popularity_rank=1)
        skippy = _track(db, "x4", "G", "Skippy", artist_popularity_rank=1,
                        skip_count=5, view_count=1)
        in_mirror = _track(db, "x5", "H", "Queued", artist_popularity_rank=1)
        _mirror(db, in_mirror.id)
        hard = _track(db, "x6", "I", "Hard", artist_popularity_rank=1)
        _negative(db, track_id=hard.id)
        banned = _track(db, "x7", "Banned", "Artist", artist_popularity_rank=1)
        _negative(db, artist="Banned", signal_type="hard_artist",
                  recovery_pending=True)
        recent = _track(db, "x8", "J", "Recent", artist_popularity_rank=1)
        _history(db, recent.id, _days_ago(5))

        picks = _read_popular_unrated_pool_sync()
        ids = _ids(picks)
        assert set(ids) == {r1.id, r2.id, r3.id}
        assert ids.index(r1.id) < ids.index(r2.id) < ids.index(r3.id)
        for excluded in (rank4, no_rank, rated, skippy, in_mirror, hard,
                         banned, recent):
            assert excluded.id not in ids
        for p in picks:
            assert p["source"] == "popular"
            assert p["vibe_id"] is None
            assert p["distance"] is None
            assert p["rationale"]
        first = next(p for p in picks if p["track_id"] == r1.id)
        assert first["rationale"] == "Popular unrated: #1 for B"

    def test_old_history_does_not_exclude(self, db):
        from app.services.suggestions_service import (
            _read_popular_unrated_pool_sync,
        )

        t = _track(db, "o1", "A", "Old", artist_popularity_rank=1)
        _history(db, t.id, _days_ago(45))
        assert _ids(_read_popular_unrated_pool_sync()) == [t.id]


class TestRediscoveryPool:
    def test_filters_and_order(self, db):
        from app.services.suggestions_service import (
            _read_rediscovery_pool_sync,
        )

        old = _track(db, "o1", "A", "Old", user_rating=10.0,
                     last_viewed_at=_days_ago(200), features=False)
        older = _track(db, "o2", "B", "Older", user_rating=10.0,
                       last_viewed_at=_days_ago(400))
        never = _track(db, "o3", "C", "Never", user_rating=10.0)
        recent = _track(db, "x1", "D", "Recent", user_rating=10.0,
                        last_viewed_at=_days_ago(30))
        unrated = _track(db, "x2", "E", "Unrated",
                         last_viewed_at=_days_ago(300))
        queued = _track(db, "x3", "F", "Queued", user_rating=10.0,
                        last_viewed_at=_days_ago(300))
        _mirror(db, queued.id)
        surfaced = _track(db, "x4", "G", "Surfaced", user_rating=10.0,
                          last_viewed_at=_days_ago(300))
        _history(db, surfaced.id, _days_ago(3))
        skippy = _track(db, "o4", "H", "Skippy", user_rating=10.0,
                        last_viewed_at=_days_ago(250), skip_count=9,
                        view_count=1)

        picks = _read_rediscovery_pool_sync()
        ids = _ids(picks)
        assert ids == [older.id, skippy.id, old.id, never.id]
        for excluded in (recent, unrated, queued, surfaced):
            assert excluded.id not in ids
        assert all(p["source"] == "rediscovery" for p in picks)
        assert all(p["vibe_id"] is None for p in picks)
        never_pick = next(p for p in picks if p["track_id"] == never.id)
        assert never_pick["rationale"] == (
            "Rediscovered favorite (last played never)"
        )

    def test_capped_at_n(self, db):
        from app.services.suggestions_service import (
            _read_rediscovery_pool_sync,
        )

        for i in range(5):
            _track(db, f"c{i}", f"A{i}", f"T{i}", user_rating=10.0,
                   last_viewed_at=_days_ago(200 + i))
        assert len(_read_rediscovery_pool_sync(n=3)) == 3


class TestNewArrivalPool:
    def test_filters_and_order(self, db):
        from app.services.suggestions_service import (
            _read_new_arrival_pool_sync,
        )

        naive = lambda d: (  # noqa: E731
            datetime.now() - timedelta(days=d)
        ).replace(microsecond=0).isoformat()
        five = _track(db, "n1", "A", "Five", added_at=naive(5),
                      features=False)
        one = _track(db, "n2", "B", "One", added_at=naive(1))
        sixty = _track(db, "x1", "C", "Sixty", added_at=naive(60))
        no_added = _track(db, "x2", "D", "NoAdded")
        rated = _track(db, "x3", "E", "Rated", user_rating=10.0,
                       added_at=naive(2))
        skippy = _track(db, "x4", "F", "Skippy", added_at=naive(2),
                        skip_count=3, view_count=0)

        picks = _read_new_arrival_pool_sync()
        ids = _ids(picks)
        assert ids == [one.id, five.id]
        for excluded in (sixty, no_added, rated, skippy):
            assert excluded.id not in ids
        assert all(p["source"] == "new_arrival" for p in picks)
        assert all(p["distance"] is None for p in picks)
        assert picks[0]["rationale"].startswith("New arrival (added ")
