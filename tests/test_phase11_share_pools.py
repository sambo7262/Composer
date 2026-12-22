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
