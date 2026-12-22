"""Phase 10 Plan 02 — Suggestions candidate filters.

SUGG-15: never queue a song rated on any album.
SUGG-16: never queue two copies of one song (mirror or same batch).
SUGG-19: skip-heavy unrated tracks are excluded; NULL skip_count never excludes.
SUGG-20: queue target is 40; weekly discovery picks range scales to (4, 9).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Generator
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, SQLModel, select


def _run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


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


@pytest.fixture(autouse=True)
def no_plex(monkeypatch):
    """Refill's Plex push branch must never reach a real server."""
    from app.services import suggestions_service

    monkeypatch.setattr(
        suggestions_service,
        "_materialize_suggestions_plex_playlist",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        suggestions_service, "update_playlist_items", AsyncMock(return_value=None),
    )


@pytest.fixture
def no_special_share_pools(monkeypatch):
    """Phase 11: empty the popular / rediscovery / new_arrival pools so a
    pre-Phase-11 refill test sees only vibe-fit picks. Apply per test only
    (never autouse) — rated anchors with NULL last_viewed_at are otherwise
    legitimately picked as rediscovery. Shares are covered live in
    tests/test_phase11_share_refill.py."""
    from app.services import suggestions_service

    for name in (
        "_read_popular_unrated_pool_sync",
        "_read_rediscovery_pool_sync",
        "_read_new_arrival_pool_sync",
    ):
        monkeypatch.setattr(suggestions_service, name, lambda *a, **k: [])


_now = lambda: datetime.now(timezone.utc).isoformat()  # noqa: E731


def _vibe(session, name, *, centroid=True):
    from app.models.vibe import Vibe

    kw = {}
    if centroid:
        kw = dict(
            centroid_energy=0.5, centroid_tempo=120.0,
            centroid_danceability=0.5, centroid_valence=0.5,
        )
    v = Vibe(
        name=name, description=name,
        spread_energy=0.1, spread_tempo=20.0,
        spread_danceability=0.1, spread_valence=0.1,
        created_at=_now(), is_active=True, **kw,
    )
    session.add(v)
    session.commit()
    session.refresh(v)
    return v


def _track(session, rk, artist, title, *, user_rating=None, features=True,
           skip_count=None, view_count=0, album=""):
    from app.models.track import Track

    kw = {}
    if features:
        kw = dict(energy=0.5, tempo=120.0, danceability=0.5, valence=0.5)
    t = Track(
        plex_rating_key=rk, artist=artist, title=title, album=album,
        user_rating=user_rating, skip_count=skip_count,
        view_count=view_count, **kw,
    )
    session.add(t)
    session.commit()
    session.refresh(t)
    return t


def _member(session, track_id, vibe_id):
    from app.models.vibe import TrackVibe

    session.add(TrackVibe(
        track_id=track_id, vibe_id=vibe_id, distance=0.1,
        assigned_at=_now(), assigned_by="cluster",
    ))
    session.commit()


def _mirror(session, track_id, position=0):
    from app.models.suggestions import SuggestionsMirror

    session.add(SuggestionsMirror(
        track_id=track_id, position=position, added_at=_now(),
    ))
    session.commit()


def _managed(session):
    from app.models.vibe import ManagedPlaylist

    session.add(ManagedPlaylist(
        kind="suggestions", vibe_id=None, plex_rating_key="",
        composer_name="Composer · Suggestions",
        last_pushed_at=_now(), track_count=0,
    ))
    session.commit()


def _mirror_track_ids(session):
    from app.models.suggestions import SuggestionsMirror

    session.expire_all()
    return [r.track_id for r in session.exec(select(SuggestionsMirror)).all()]


def _setup_vibe_with_member(session, name="v"):
    """Active vibe with one rated TrackVibe member so pool weights exist."""
    v = _vibe(session, name)
    anchor = _track(
        session, f"anchor-{name}", f"Anchor {name}", "Anchor Song",
        user_rating=10.0,
    )
    _member(session, anchor.id, v.id)
    return v


# ---------------------------------------------------------------------------
# Constants (SUGG-20)
# ---------------------------------------------------------------------------


class TestConstants:
    def test_target_size_is_40(self):
        from app.services.suggestions_service import SUGGESTIONS_TARGET_SIZE

        assert SUGGESTIONS_TARGET_SIZE == 40

    def test_skip_min_is_2(self):
        from app.services.suggestions_service import SUGGESTIONS_SKIP_MIN

        assert SUGGESTIONS_SKIP_MIN == 2

    def test_maybe_schedule_refill_empty_mirror_deficit_40(self, db, monkeypatch):
        from app.services import suggestions_service

        mock_refill = AsyncMock(return_value=None)
        monkeypatch.setattr(suggestions_service, "refill_mirror_sql", mock_refill)
        assert _run_async(suggestions_service.maybe_schedule_refill()) == 40
        mock_refill.assert_awaited_once()


# ---------------------------------------------------------------------------
# Refill: rated-song filter (SUGG-15)
# ---------------------------------------------------------------------------


class TestRefillRatedSongFilter:
    def test_unrated_copy_of_rated_song_not_picked(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe_with_member(db)
        _track(db, "r1", "A", "Song", user_rating=10.0, album="Album 1")
        dup = _track(db, "u1", " a ", "SONG ", album="Album 2")
        ok = _track(db, "u2", "B", "Other")

        result = _run_async(refill_mirror_sql(target=5))

        ids = _mirror_track_ids(db)
        assert dup.id not in ids
        assert ok.id in ids
        assert result.picks_made == 1

    def test_rated_only_library_yields_zero_picks(self, db):
        """Phase 11 note: at target=3 the rediscovery share rounds to 0
        slots, so rated tracks stay out. Rediscovery of rated tracks is
        covered in tests/test_phase11_share_refill.py."""
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        v = _setup_vibe_with_member(db)
        for i in range(3):
            t = _track(db, f"r{i}", "A", f"R{i}", user_rating=10.0)
            _member(db, t.id, v.id)

        result = _run_async(refill_mirror_sql(target=3))
        assert result.picks_made == 0
        assert _mirror_track_ids(db) == []


# ---------------------------------------------------------------------------
# Refill: song dedupe (SUGG-16)
# ---------------------------------------------------------------------------


class TestRefillSongDedupe:
    def test_mirror_copy_blocks_second_copy(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe_with_member(db)
        copy1 = _track(db, "c1", "A", "Song", album="Album 1")
        _mirror(db, copy1.id)
        copy2 = _track(db, "c2", "A", "Song", album="Best Of")
        other = _track(db, "o1", "B", "Other")

        _run_async(refill_mirror_sql(target=5))

        ids = _mirror_track_ids(db)
        assert copy2.id not in ids
        assert other.id in ids

    def test_two_copies_in_pool_yield_one_pick(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe_with_member(db)
        c1 = _track(db, "c1", "A", "Song", album="Album 1")
        c2 = _track(db, "c2", "a", "song", album="Best Of")

        _run_async(refill_mirror_sql(target=5))

        ids = set(_mirror_track_ids(db))
        assert len(ids & {c1.id, c2.id}) == 1

    def test_two_copies_across_two_vibes_yield_one_pick(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe_with_member(db, "v1")
        _setup_vibe_with_member(db, "v2")
        c1 = _track(db, "c1", "A", "Song", album="Album 1")
        c2 = _track(db, "c2", "A", "Song", album="Best Of")

        _run_async(refill_mirror_sql(target=10))

        ids = set(_mirror_track_ids(db))
        assert len(ids & {c1.id, c2.id}) == 1

    def test_select_diverse_picks_dedupes_and_mutates_set(self):
        from app.services.suggestions_service import select_diverse_picks

        pool = [
            {"track_id": 1, "artist": "A", "title": "Song"},
            {"track_id": 2, "artist": "a ", "title": "SONG"},
            {"track_id": 3, "artist": "B", "title": "Other"},
            {"track_id": 4, "artist": "C", "title": "Taken"},
        ]
        taken = {("c", "taken")}
        chosen = select_diverse_picks(pool, 10, {}, set(), song_keys_taken=taken)
        ids = {p["track_id"] for p in chosen}
        assert len(ids & {1, 2}) == 1
        assert 3 in ids
        assert 4 not in ids
        assert ("a", "song") in taken and ("b", "other") in taken

    def test_select_diverse_picks_without_kwarg_unchanged(self):
        from app.services.suggestions_service import select_diverse_picks

        pool = [
            {"track_id": 1, "artist": "A", "title": "Song"},
            {"track_id": 2, "artist": "A", "title": "Song"},
        ]
        chosen = select_diverse_picks(pool, 10, {}, set())
        assert {p["track_id"] for p in chosen} == {1, 2}


# ---------------------------------------------------------------------------
# Refill: skip filter (SUGG-19)
# ---------------------------------------------------------------------------


class TestRefillSkipFilter:
    def test_unrated_pool_skip_rule(self, db):
        from app.services.suggestions_service import (
            _read_top_n_unrated_for_vibe_sync,
        )

        v = _setup_vibe_with_member(db)
        excluded = _track(db, "s1", "A", "S1", skip_count=2, view_count=1)
        played_more = _track(db, "s2", "B", "S2", skip_count=2, view_count=3)
        below_min = _track(db, "s3", "C", "S3", skip_count=1, view_count=0)
        no_signal = _track(db, "s4", "D", "S4", skip_count=None, view_count=0)
        equal = _track(db, "s5", "E", "S5", skip_count=3, view_count=3)

        ids = {p["track_id"] for p in _read_top_n_unrated_for_vibe_sync(v.id, 100)}
        assert excluded.id not in ids
        assert equal.id not in ids
        assert played_more.id in ids
        assert below_min.id in ids
        assert no_signal.id in ids

    def test_count_skip_excluded_tracks(self, db):
        from app.services.suggestions_service import (
            _count_skip_excluded_tracks_sync,
        )

        _track(db, "s1", "A", "S1", skip_count=2, view_count=1)
        _track(db, "s2", "B", "S2", skip_count=2, view_count=3)
        _track(db, "s3", "C", "S3", skip_count=None)
        # Rated skip-heavy tracks are not counted (rule is for unrated only).
        _track(db, "s4", "D", "S4", skip_count=5, view_count=0, user_rating=10.0)
        assert _count_skip_excluded_tracks_sync() == 1


# ---------------------------------------------------------------------------
# Refill: bounded second pass
# ---------------------------------------------------------------------------


class TestRefillSecondPass:
    @pytest.mark.usefixtures("no_special_share_pools")
    def test_empty_vibe_share_filled_from_other_vibe(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        # Vibe A: heavy weight (many rated members) but NULL centroid →
        # empty unrated pool.
        va = _vibe(db, "A", centroid=False)
        for i in range(10):
            t = _track(db, f"ra{i}", f"RA{i}", f"Rated A {i}", user_rating=10.0)
            _member(db, t.id, va.id)
        # Vibe B: light weight, centroid set.
        vb = _setup_vibe_with_member(db, "B")
        b_ids = set()
        for i in range(60):
            t = _track(db, f"u{i}", f"Artist {i % 30}", f"Unrated {i}")
            b_ids.add(t.id)

        result = _run_async(refill_mirror_sql(target=40))

        ids = _mirror_track_ids(db)
        assert result.picks_made == 40
        assert len(ids) == 40
        assert set(ids) <= b_ids
        assert vb.id  # vibe B existed

    @pytest.mark.usefixtures("no_special_share_pools")
    def test_deficit_one_heaviest_vibe_empty_fills_from_unallocated_vibe(self, db):
        """Review CR-01: a play refill (deficit 1) allocates its single slot
        to the heaviest vibe. If that vibe's pool is empty, the second pass
        must lazily fetch vibes that got 0 allocation, not write 0 picks."""
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        va = _vibe(db, "A", centroid=False)  # heavy, empty unrated pool
        for i in range(10):
            t = _track(db, f"ra{i}", f"RA{i}", f"Rated A {i}", user_rating=10.0)
            _member(db, t.id, va.id)
        _setup_vibe_with_member(db, "B")  # light, has candidates
        for i in range(39):
            t = _track(db, f"m{i}", f"Queued {i}", f"Queued {i}")
            _mirror(db, t.id, position=i)
        b_ids = set()
        for i in range(10):
            t = _track(db, f"u{i}", f"Artist {i}", f"Unrated {i}")
            b_ids.add(t.id)

        result = _run_async(refill_mirror_sql(target=40))

        assert result.picks_made == 1
        assert len(_mirror_track_ids(db)) == 40
        assert set(_mirror_track_ids(db)) & b_ids

    @pytest.mark.usefixtures("no_special_share_pools")
    def test_warns_when_pools_exhausted(self, db, caplog):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe_with_member(db)
        for i in range(3):
            _track(db, f"u{i}", f"Artist {i}", f"Unrated {i}")

        with caplog.at_level(logging.WARNING, logger="app.services.suggestions_service"):
            result = _run_async(refill_mirror_sql(target=10))
        assert result.picks_made == 3
        assert any("after second pass" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Refill: observability
# ---------------------------------------------------------------------------


class TestRefillFilterLog:
    def test_logs_rated_and_skip_excluded_counts(self, db, caplog):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe_with_member(db)
        _track(db, "r1", "A", "Song", user_rating=10.0)
        _track(db, "u1", "A", "Song", album="Best Of")   # rated-song excluded
        _track(db, "u2", "B", "Song2", album="Other")    # rated-song excluded
        _track(db, "r2", "B", "Song2", user_rating=8.0)
        _track(db, "s1", "C", "Skip", skip_count=4, view_count=0)
        _track(db, "ok", "D", "Fine")

        with caplog.at_level(logging.INFO, logger="app.services.suggestions_service"):
            _run_async(refill_mirror_sql(target=5))

        lines = [
            r.getMessage() for r in caplog.records
            if "rated-song excluded=" in r.getMessage()
        ]
        assert len(lines) == 1
        assert "rated-song excluded=2" in lines[0]
        assert "skip excluded=1" in lines[0]


# ---------------------------------------------------------------------------
# Discovery pool filters (SUGG-15 / SUGG-16 / SUGG-19) + picks range (SUGG-20)
# ---------------------------------------------------------------------------


@pytest.fixture
def db_discovery(db, test_engine):
    """Discovery reads negativesignal / suggestionhistory tables too."""
    from app.models.suggestions import (  # noqa: F401
        NegativeSignal,
        RefillTriggerLog,
        SuggestionHistory,
    )

    SQLModel.metadata.create_all(test_engine)
    return db


class TestDiscoveryEligibleFilters:
    def test_excludes_rated_song_on_any_album(self, db_discovery):
        from app.services.suggestions_discovery import _read_discovery_eligible_sync

        db = db_discovery
        rated = _track(db, "r1", "A", "Song", user_rating=10.0, album="Album 1")
        copy = _track(db, "u1", "a", " song", album="Best Of")
        ok = _track(db, "u2", "B", "Other")

        ids = {c["track_id"] for c in _read_discovery_eligible_sync()}
        assert rated.id not in ids
        assert copy.id not in ids
        assert ok.id in ids

    def test_excludes_mirror_song_copies(self, db_discovery):
        from app.services.suggestions_discovery import _read_discovery_eligible_sync

        db = db_discovery
        queued = _track(db, "q1", "A", "Song", album="Album 1")
        _mirror(db, queued.id)
        copy = _track(db, "q2", "A", "Song", album="Best Of")
        ok = _track(db, "u2", "B", "Other")

        ids = {c["track_id"] for c in _read_discovery_eligible_sync()}
        assert queued.id not in ids
        assert copy.id not in ids
        assert ok.id in ids

    def test_keeps_only_first_copy_in_pool(self, db_discovery):
        from app.services.suggestions_discovery import _read_discovery_eligible_sync

        db = db_discovery
        first = _track(db, "c1", "A", "Song", album="Album 1")
        second = _track(db, "c2", "A", "Song", album="Best Of")

        ids = {c["track_id"] for c in _read_discovery_eligible_sync()}
        assert first.id in ids
        assert second.id not in ids

    def test_skip_filter(self, db_discovery):
        from app.services.suggestions_discovery import _read_discovery_eligible_sync

        db = db_discovery
        skipped = _track(db, "s1", "A", "S1", skip_count=3, view_count=1)
        null_skip = _track(db, "s2", "B", "S2", skip_count=None)
        played_more = _track(db, "s3", "C", "S3", skip_count=2, view_count=5)

        ids = {c["track_id"] for c in _read_discovery_eligible_sync()}
        assert skipped.id not in ids
        assert null_skip.id in ids
        assert played_more.id in ids

    def test_logs_one_filter_line(self, db_discovery, caplog):
        from app.services.suggestions_discovery import _read_discovery_eligible_sync

        db = db_discovery
        _track(db, "r1", "A", "Song", user_rating=10.0)
        _track(db, "u1", "A", "Song", album="Best Of")
        _track(db, "s1", "B", "Skip", skip_count=4, view_count=0)
        _track(db, "c1", "C", "Dup", album="1")
        _track(db, "c2", "C", "Dup", album="2")
        _track(db, "ok", "D", "Fine")

        with caplog.at_level(logging.INFO, logger="app.services.suggestions_discovery"):
            pool = _read_discovery_eligible_sync()

        lines = [
            r.getMessage() for r in caplog.records
            if "rated-song excluded=" in r.getMessage()
        ]
        assert len(lines) == 1
        assert "rated-song excluded=2" in lines[0]
        assert "mirror/dup excluded=1" in lines[0]
        assert "skip excluded=1" in lines[0]
        assert f"kept={len(pool)}" in lines[0]


class TestDiscoveryPicksRange:
    def test_range_constant(self):
        from app.services.suggestions_discovery import WEEKLY_DISCOVERY_PICKS_RANGE

        assert WEEKLY_DISCOVERY_PICKS_RANGE == (4, 9)

    @pytest.mark.parametrize(
        "plays,expected",
        [(0, 4), (10, 4), (11, 7), (25, 7), (26, 9), (500, 9)],
    )
    def test_adaptive_pick_count(self, plays, expected):
        from app.services.suggestions_discovery import compute_adaptive_pick_count

        assert compute_adaptive_pick_count(plays) == expected
