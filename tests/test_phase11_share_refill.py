"""Phase 11 Plan 02 — share-aware refill_mirror_sql.

SUGG-21: every refill builds the queue from shares 24/8/4/4 against the
queue's CURRENT composition (D-04).
SUGG-25: any special-share shortfall overflows into vibe-fit (D-05) — the
queue never stalls short (critical invariant).
SUGG-22/23/24 pools run live here; variety rules hold across shares.
D-10: rediscovery rows are never evicted by rated-song cleanup paths.
D-11: each batch is shuffled before positions are written.

Every test here runs with ALL special-share pools live (no stubs).
"""
from __future__ import annotations

import asyncio
import logging
import random as _stdlib_random
from datetime import datetime, timedelta, timezone
from typing import Generator
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlmodel import Session, SQLModel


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


def _iso(days_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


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
        created_at=_iso(), is_active=True, **kw,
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


def _member(session, track_id, vibe_id):
    from app.models.vibe import TrackVibe

    session.add(TrackVibe(
        track_id=track_id, vibe_id=vibe_id, distance=0.1,
        assigned_at=_iso(), assigned_by="cluster",
    ))
    session.commit()


def _mirror(session, track_id, position=0, source=None):
    from app.models.suggestions import SuggestionsMirror

    session.add(SuggestionsMirror(
        track_id=track_id, position=position, added_at=_iso(), source=source,
    ))
    session.commit()


def _managed(session, rk=""):
    from app.models.vibe import ManagedPlaylist

    session.add(ManagedPlaylist(
        kind="suggestions", vibe_id=None, plex_rating_key=rk,
        composer_name="Composer · Suggestions",
        last_pushed_at=_iso(), track_count=0,
    ))
    session.commit()


def _rows(session):
    """[(track_id, source, position, user_rating)] ordered by position."""
    session.expire_all()
    return session.execute(text(
        "SELECT sm.track_id, sm.source, sm.position, t.user_rating "
        "FROM suggestionsmirror sm JOIN track t ON t.id = sm.track_id "
        "ORDER BY sm.position ASC, sm.id ASC"
    )).all()


def _source_counts(session):
    counts = {}
    for _tid, src, _pos, _r in _rows(session):
        counts[src] = counts.get(src, 0) + 1
    return counts


def _setup_vibe(session, name="v", *, centroid=True, members=1):
    """Active vibe with rated anchor members (played recently, so they are
    NOT rediscovery-eligible)."""
    v = _vibe(session, name, centroid=centroid)
    for i in range(members):
        a = _track(
            session, f"anchor-{name}-{i}", f"Anchor {name} {i}",
            f"Anchor Song {i}", user_rating=10.0, last_viewed_at=_iso(1),
        )
        _member(session, a.id, v.id)
    return v


def _vibe_tracks(session, n, prefix="vt"):
    """Unrated featured tracks on distinct artists (vibe-fit candidates)."""
    return [
        _track(session, f"{prefix}{i}", f"{prefix} Artist {i}", f"{prefix} {i}")
        for i in range(n)
    ]


def _popular_tracks(session, n, prefix="pop"):
    return [
        _track(session, f"{prefix}{i}", f"{prefix} Artist {i}", f"{prefix} {i}",
               features=False, artist_popularity_rank=1 + (i % 3))
        for i in range(n)
    ]


def _rediscovery_tracks(session, n, prefix="red"):
    return [
        _track(session, f"{prefix}{i}", f"{prefix} Artist {i}", f"{prefix} {i}",
               features=False, user_rating=10.0,
               last_viewed_at=_iso(200 + i))
        for i in range(n)
    ]


def _new_arrival_tracks(session, n, prefix="new"):
    return [
        _track(session, f"{prefix}{i}", f"{prefix} Artist {i}", f"{prefix} {i}",
               features=False, added_at=_iso(5))
        for i in range(n)
    ]


def _seed_mirror(session, counts):
    """Seed the mirror with ``counts`` rows per source, distinct artists,
    tracks without features (so they never matter for pools)."""
    pos = 0
    for src, n in counts.items():
        for i in range(n):
            t = _track(
                session, f"seed-{src}-{i}", f"Seed {src} {i}",
                f"Seed {src} {i}", features=False,
                user_rating=(10.0 if src == "rediscovery" else None),
                last_viewed_at=_iso(1),
            )
            _mirror(session, t.id, position=pos,
                    source=(None if src == "legacy" else src))
            pos += 1


def _share_log(caplog):
    lines = [
        r.getMessage() for r in caplog.records
        if r.getMessage().startswith("refill shares:")
    ]
    assert len(lines) == 1, lines
    return lines[0]


# ---------------------------------------------------------------------------
# Full refills
# ---------------------------------------------------------------------------


class TestFullRefill:
    def test_no_stall_all_special_pools_empty(self, db, caplog):
        """CRITICAL: every special pool empty → still 40 vibe_fit rows."""
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _setup_vibe(db, "B")
        for i in range(60):
            _track(db, f"u{i}", f"Artist {i % 30}", f"Unrated {i}")

        with caplog.at_level(logging.INFO, logger="app.services.suggestions_service"):
            result = _run_async(refill_mirror_sql())

        rows = _rows(db)
        assert result.picks_made == 40
        assert len(rows) == 40
        assert {r[1] for r in rows} == {"vibe_fit"}
        line = _share_log(caplog)
        assert "overflow=16" in line
        assert "vibe_fit=40/40" in line
        assert "popular=0/8" in line
        assert "rediscovery=0/4" in line
        assert "new_arrival=0/4" in line

    def test_full_mix_exact_24_8_4_4(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _vibe_tracks(db, 40)
        _popular_tracks(db, 30)
        _rediscovery_tracks(db, 20)
        _new_arrival_tracks(db, 20)

        result = _run_async(refill_mirror_sql())

        assert result.picks_made == 40
        assert _source_counts(db) == {
            "vibe_fit": 24, "popular": 8, "rediscovery": 4, "new_arrival": 4,
        }
        for _tid, src, _pos, rating in _rows(db):
            if src == "rediscovery":
                assert rating is not None and rating > 0
            else:
                assert rating is None or rating == 0

    def test_rediscovery_ceiling(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _vibe_tracks(db, 40)
        _popular_tracks(db, 30)
        _rediscovery_tracks(db, 200)
        _new_arrival_tracks(db, 20)

        _run_async(refill_mirror_sql())
        assert _source_counts(db).get("rediscovery", 0) == 4
        assert len(_rows(db)) == 40

    def test_no_llm_called(self, db, monkeypatch):
        from app.services import suggestions_service
        from app.services.suggestions_service import refill_mirror_sql

        def _boom(*_a, **_k):
            raise AssertionError("LLM client must not be used by refill")

        monkeypatch.setattr(suggestions_service, "_get_anthropic_client", _boom)
        monkeypatch.setattr(
            suggestions_service, "_get_anthropic_client_sync", _boom,
        )
        _managed(db)
        _setup_vibe(db, "A")
        _vibe_tracks(db, 40)
        _popular_tracks(db, 10)
        _rediscovery_tracks(db, 5)
        _new_arrival_tracks(db, 5)

        result = _run_async(refill_mirror_sql())
        assert result.picks_made == 40

    def test_batch_is_shuffled(self, db, monkeypatch):
        from app.services import suggestions_service
        from app.services.suggestions_service import refill_mirror_sql

        calls = []

        def _spy_shuffle(lst):
            calls.append([p.get("source") for p in lst])
            _stdlib_random.Random(42).shuffle(lst)

        monkeypatch.setattr(suggestions_service.random, "shuffle", _spy_shuffle)
        _managed(db)
        _setup_vibe(db, "A")
        _vibe_tracks(db, 40)
        _popular_tracks(db, 30)
        _rediscovery_tracks(db, 20)
        _new_arrival_tracks(db, 20)

        _run_async(refill_mirror_sql())

        assert len(calls) == 1
        assert len(calls[0]) == 40
        # Pre-shuffle the batch is grouped by share (popular block first).
        assert calls[0][:8] == ["popular"] * 8
        positions = [pos for _t, src, pos, _r in _rows(db) if src == "popular"]
        assert len(positions) == 8
        assert max(positions) - min(positions) > 7  # not one contiguous block


# ---------------------------------------------------------------------------
# Deficit-1 (on-play) refills against current composition
# ---------------------------------------------------------------------------


class TestDeficitOne:
    def test_popular_played_refills_popular(self, db, caplog):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _seed_mirror(db, {"vibe_fit": 24, "popular": 7,
                          "rediscovery": 4, "new_arrival": 4})
        _vibe_tracks(db, 10)
        _popular_tracks(db, 5)

        with caplog.at_level(logging.INFO, logger="app.services.suggestions_service"):
            result = _run_async(refill_mirror_sql())

        assert result.picks_made == 1
        assert _source_counts(db) == {
            "vibe_fit": 24, "popular": 8, "rediscovery": 4, "new_arrival": 4,
        }
        assert "popular=1/1" in _share_log(caplog)

    def test_vibe_fit_played_refills_vibe_fit(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _seed_mirror(db, {"vibe_fit": 23, "popular": 8,
                          "rediscovery": 4, "new_arrival": 4})
        _vibe_tracks(db, 10)
        _popular_tracks(db, 5)
        _new_arrival_tracks(db, 5)
        _rediscovery_tracks(db, 5)

        result = _run_async(refill_mirror_sql())

        assert result.picks_made == 1
        assert _source_counts(db)["vibe_fit"] == 24
        assert len(_rows(db)) == 40

    def test_new_arrival_played_empty_pool_overflows(self, db, caplog):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _seed_mirror(db, {"vibe_fit": 24, "popular": 8,
                          "rediscovery": 4, "new_arrival": 3})
        _vibe_tracks(db, 10)

        with caplog.at_level(logging.INFO, logger="app.services.suggestions_service"):
            result = _run_async(refill_mirror_sql())

        assert result.picks_made == 1
        counts = _source_counts(db)
        assert counts["vibe_fit"] == 25
        assert counts["new_arrival"] == 3
        assert len(_rows(db)) == 40
        line = _share_log(caplog)
        assert "new_arrival=0/1" in line
        assert "overflow=1" in line

    def test_overflow_heaviest_vibe_empty_lazy_fetch(self, db):
        """Stall guard: deficit-1 overflow where the heaviest vibe has a NULL
        centroid still lands via the lazy fetch of an unallocated vibe."""
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A", centroid=False, members=10)  # heavy, empty pool
        _setup_vibe(db, "B")  # light, has candidates
        _seed_mirror(db, {"vibe_fit": 24, "popular": 8,
                          "rediscovery": 4, "new_arrival": 3})
        vt = {t.id for t in _vibe_tracks(db, 10)}

        result = _run_async(refill_mirror_sql())

        assert result.picks_made == 1
        assert len(_rows(db)) == 40
        new_ids = {r[0] for r in _rows(db) if r[0] in vt}
        assert len(new_ids) == 1

    def test_legacy_null_rows_count_as_vibe_fit(self, db, caplog):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _seed_mirror(db, {"legacy": 39})
        _vibe_tracks(db, 5)
        pop = {t.id for t in _popular_tracks(db, 5)}

        with caplog.at_level(logging.INFO, logger="app.services.suggestions_service"):
            result = _run_async(refill_mirror_sql())

        assert result.picks_made == 1
        added = [r for r in _rows(db) if r[1] is not None]
        assert len(added) == 1
        assert added[0][1] == "popular"
        assert added[0][0] in pop
        assert "popular=1/1" in _share_log(caplog)


# ---------------------------------------------------------------------------
# Variety rules across shares (all shares live)
# ---------------------------------------------------------------------------


class TestVarietyAcrossShares:
    def test_rated_song_filter_specials(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _vibe_tracks(db, 50)
        # Song S rated on album 1 (recently played → not rediscovery).
        _track(db, "rs", "Band", "Hit", user_rating=10.0, album="Album 1",
               features=False, last_viewed_at=_iso(1))
        pop_dup = _track(db, "pd", "band ", "HIT", album="Best Of",
                         features=False, artist_popularity_rank=1)
        _track(db, "rs2", "Group", "Single", user_rating=10.0,
               album="Album 1", features=False, last_viewed_at=_iso(1))
        new_dup = _track(db, "nd", "Group", "Single", album="Deluxe",
                         features=False, added_at=_iso(3))
        # Rediscovery pick is itself rated — must NOT be dropped.
        red = _track(db, "red", "Old Fave", "Classic", user_rating=10.0,
                     features=False, last_viewed_at=_iso(300))

        _run_async(refill_mirror_sql())

        rows = {r[0]: r[1] for r in _rows(db)}
        assert pop_dup.id not in rows
        assert new_dup.id not in rows
        assert rows.get(red.id) == "rediscovery"
        assert len(rows) == 40

    def test_song_dedupe_across_popular_and_new_arrival(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _vibe_tracks(db, 50)
        c1 = _track(db, "c1", "Dup Artist", "Same Song", album="Album",
                    features=False, artist_popularity_rank=1)
        c2 = _track(db, "c2", "dup artist", "same song ", album="Reissue",
                    features=False, added_at=_iso(2))

        _run_async(refill_mirror_sql())

        ids = {r[0] for r in _rows(db)}
        assert len(ids & {c1.id, c2.id}) == 1
        assert len(ids) == 40

    def test_rediscovery_deduped_against_mirror(self, db, caplog):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        queued = _track(db, "q", "Singer", "Ballad", album="Live",
                        features=False)
        _mirror(db, queued.id, source="vibe_fit")
        rated = _track(db, "rq", "Singer", "Ballad", album="Studio",
                       user_rating=10.0, features=False,
                       last_viewed_at=_iso(200))
        _vibe_tracks(db, 50)

        with caplog.at_level(logging.INFO, logger="app.services.suggestions_service"):
            _run_async(refill_mirror_sql())

        ids = {r[0] for r in _rows(db)}
        assert rated.id not in ids
        assert len(ids) == 40
        line = _share_log(caplog)
        assert "rediscovery=0/4" in line
        assert "overflow=16" in line

    def test_skip_heavy_excluded_from_live_special_shares(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _vibe_tracks(db, 40)
        _popular_tracks(db, 20)
        _new_arrival_tracks(db, 20)
        skip_ids = set()
        for i in range(5):
            skip_ids.add(_track(
                db, f"sp{i}", f"Skip Pop {i}", f"SP {i}", features=False,
                skip_count=5, view_count=1, artist_popularity_rank=1,
            ).id)
            skip_ids.add(_track(
                db, f"sn{i}", f"Skip New {i}", f"SN {i}", features=False,
                skip_count=5, view_count=1, added_at=_iso(5),
            ).id)

        _run_async(refill_mirror_sql())

        ids = {r[0] for r in _rows(db)}
        assert len(ids) == 40
        assert not (ids & skip_ids)

    def test_per_artist_cap_across_shares(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        big_ids = set()
        for i in range(10):
            big_ids.add(_track(
                db, f"bp{i}", "Big Artist", f"Big Pop {i}", features=False,
                artist_popularity_rank=1 + (i % 3),
            ).id)
            big_ids.add(_track(db, f"bv{i}", "Big Artist", f"Big Vibe {i}").id)
        _vibe_tracks(db, 60)
        _popular_tracks(db, 20)

        _run_async(refill_mirror_sql())

        ids = {r[0] for r in _rows(db)}
        assert len(ids) == 40
        assert len(ids & big_ids) <= 2


# ---------------------------------------------------------------------------
# D-10: rediscovery rows survive rated-song eviction paths
# ---------------------------------------------------------------------------


@pytest.fixture
def removal_mocks(monkeypatch):
    from app.services import suggestions_service

    push = AsyncMock(return_value=0)
    refill = AsyncMock(return_value=0)
    monkeypatch.setattr(
        suggestions_service, "_push_removals_to_suggestions_plex", push,
    )
    monkeypatch.setattr(suggestions_service, "maybe_schedule_refill", refill)
    return push, refill


def _mirror_ids(session):
    return {r[0] for r in _rows(session)}


class TestRediscoveryProtection:
    def test_rating_hook_leaves_rediscovery_row(self, db, removal_mocks):
        from app.services.suggestions_service import remove_rated_song_from_queue

        push, refill = removal_mocks
        fave = _track(db, "fave", "Old Fave", "Classic", user_rating=10.0,
                      features=False, last_viewed_at=_iso(300))
        _mirror(db, fave.id, source="rediscovery")

        removed = _run_async(remove_rated_song_from_queue("fave"))

        assert removed == 0
        assert fave.id in _mirror_ids(db)
        push.assert_not_awaited()
        refill.assert_not_awaited()

    def test_rating_hook_still_evicts_vibe_fit_sibling(self, db, removal_mocks):
        from app.services.suggestions_service import remove_rated_song_from_queue

        push, refill = removal_mocks
        queued = _track(db, "q1", "Band", "Tune", album="Live", features=False)
        _mirror(db, queued.id, source="vibe_fit")
        _track(db, "r1", "Band", "Tune", album="Studio", user_rating=10.0,
               features=False)

        removed = _run_async(remove_rated_song_from_queue("r1"))

        assert removed == 1
        assert queued.id not in _mirror_ids(db)
        push.assert_awaited_once()
        refill.assert_awaited_once()

    def test_rating_hook_evicts_legacy_null_source_row(self, db, removal_mocks):
        from app.services.suggestions_service import remove_rated_song_from_queue

        queued = _track(db, "q1", "Band", "Tune", album="Live", features=False)
        _mirror(db, queued.id, source=None)
        _track(db, "r1", "Band", "Tune", album="Studio", user_rating=10.0,
               features=False)

        assert _run_async(remove_rated_song_from_queue("r1")) == 1
        assert queued.id not in _mirror_ids(db)

    def test_one_shot_dedupe_skips_rediscovery_rows(self, db):
        from app.services.suggestions_service import (
            _delete_mirror_song_violations_sync,
        )

        fave = _track(db, "fave", "Old Fave", "Classic", user_rating=10.0,
                      features=False, last_viewed_at=_iso(300))
        _mirror(db, fave.id, position=0, source="rediscovery")
        vf = _track(db, "vf", "Band", "Tune", album="Live", features=False)
        _mirror(db, vf.id, position=1, source="vibe_fit")
        _track(db, "r1", "Band", "Tune", album="Studio", user_rating=10.0,
               features=False)

        removed, rated_n, dup_n = _delete_mirror_song_violations_sync()

        assert removed == ["vf"]
        assert rated_n == 1
        assert dup_n == 0
        ids = _mirror_ids(db)
        assert fave.id in ids
        assert vf.id not in ids


# ---------------------------------------------------------------------------
# Phase 11 code review fixes (11-REVIEW.md CR-01..CR-03, WR-02)
# ---------------------------------------------------------------------------


class TestReviewFixes:
    def test_empty_special_pool_passes_slot_to_next_special(self, db):
        """CR-02: new_arrival has the largest want but an empty pool; its
        slot must go to rediscovery (still under target), not vibe_fit."""
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        # 39 rows: new_arrival want 4 (empty pool), rediscovery want 1.
        _seed_mirror(db, {"vibe_fit": 28, "popular": 8,
                          "rediscovery": 3, "new_arrival": 0})
        _vibe_tracks(db, 10)
        _rediscovery_tracks(db, 5)

        result = _run_async(refill_mirror_sql())

        assert result.picks_made == 1
        counts = _source_counts(db)
        assert counts["rediscovery"] == 4
        assert counts["vibe_fit"] == 28

    def test_vibe_fit_dry_backfills_from_popular(self, db):
        """CR-03: vibe-fit has no candidates (unrated tracks lack features);
        the queue must still reach target from the popular pool."""
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _seed_mirror(db, {"vibe_fit": 23, "popular": 8,
                          "rediscovery": 4, "new_arrival": 4})
        _popular_tracks(db, 20)

        result = _run_async(refill_mirror_sql())

        assert result.picks_made == 1
        assert len(_rows(db)) == 40
        assert _source_counts(db)["popular"] == 9

    def test_backfill_never_exceeds_rediscovery_cap(self, db):
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _seed_mirror(db, {"vibe_fit": 20})
        _rediscovery_tracks(db, 30)

        _run_async(refill_mirror_sql())

        assert _source_counts(db)["rediscovery"] <= 4

    def test_concurrent_refills_do_not_overfill(self, db):
        """WR-02: overlapping refills are serialized."""
        from app.services.suggestions_service import refill_mirror_sql

        _managed(db)
        _setup_vibe(db, "A")
        _vibe_tracks(db, 60)
        _popular_tracks(db, 20)

        async def _both():
            await asyncio.gather(refill_mirror_sql(), refill_mirror_sql())

        _run_async(_both())
        assert len(_rows(db)) == 40


class TestLastViewedNormalization:
    def test_epoch_string_becomes_iso_utc(self):
        from app.services.event_handlers import normalize_last_viewed_at

        assert normalize_last_viewed_at("1766400000").startswith("2025-12-22T")
        assert normalize_last_viewed_at("1766400000").endswith("+00:00")

    def test_iso_and_none_pass_through(self):
        from app.services.event_handlers import normalize_last_viewed_at

        iso = "2026-01-02T03:04:05+00:00"
        assert normalize_last_viewed_at(iso) == iso
        assert normalize_last_viewed_at(None) is None

    def test_startup_normalizes_existing_epoch_rows(self, db, test_engine):
        from app.database import _normalize_epoch_last_viewed_at

        epoch = _track(db, "ep", "Ep", "Ep", last_viewed_at="1766400000")
        iso = _track(db, "is", "Is", "Is", last_viewed_at="2026-01-02T03:04:05+00:00")

        assert _normalize_epoch_last_viewed_at(test_engine) == 1
        assert _normalize_epoch_last_viewed_at(test_engine) == 0  # idempotent
        db.expire_all()
        from app.models.track import Track
        assert db.get(Track, epoch.id).last_viewed_at.startswith("2025-12-22T")
        assert db.get(Track, iso.id).last_viewed_at == "2026-01-02T03:04:05+00:00"

    def test_recent_webhook_play_not_rediscovered(self, db):
        """CR-01 end-to-end: a 5★ track played yesterday via webhook (epoch
        string, normalized on write) is not rediscovery-eligible."""
        from app.services.event_handlers import _update_track_play_sync
        from app.services.suggestions_service import _read_rediscovery_pool_sync

        t = _track(db, "fav", "Fav", "Fav", user_rating=10.0,
                   last_viewed_at=_iso(400))
        yesterday = int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp())
        _update_track_play_sync("fav", str(yesterday))

        ids = {p["track_id"] for p in _read_rediscovery_pool_sync()}
        assert t.id not in ids
