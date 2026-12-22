"""Phase 10 Plan 03 — rated-song queue cleanup.

SUGG-17: rating a track evicts every queued copy of that song (any album,
         including the rated track itself) from SuggestionsMirror + Plex.
SUGG-18: one-shot MigrationLog-gated cleanup of carry-over rated-song rows
         and duplicate song copies (keeps the oldest).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Generator, List, Optional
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


@pytest.fixture
def mocks(monkeypatch):
    """Swap the Plex remover + refill at the suggestions_service module layer."""
    from app.services import suggestions_service

    plex = AsyncMock(return_value=0)
    refill = AsyncMock(return_value=0)
    monkeypatch.setattr(
        suggestions_service, "remove_tracks_from_suggestions_playlist", plex,
    )
    monkeypatch.setattr(suggestions_service, "maybe_schedule_refill", refill)
    return plex, refill


_BASE = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _track(session, rk, artist, title, *, rating: Optional[float] = None):
    from app.models.track import Track

    t = Track(plex_rating_key=rk, artist=artist, title=title, user_rating=rating)
    session.add(t)
    session.commit()
    session.refresh(t)
    return t


def _queue(session, track, minute: int):
    from app.models.suggestions import SuggestionsMirror

    session.add(SuggestionsMirror(
        track_id=track.id, position=minute,
        added_at=(_BASE + timedelta(minutes=minute)).isoformat(),
    ))
    session.commit()


def _mirror_rks(session) -> List[str]:
    from app.models.suggestions import SuggestionsMirror
    from app.models.track import Track

    session.expire_all()
    rows = session.exec(
        select(Track.plex_rating_key).join(
            SuggestionsMirror, SuggestionsMirror.track_id == Track.id,
        )
    ).all()
    return sorted(rows)


def _managed(session, rk: str = "999"):
    from app.models.vibe import ManagedPlaylist

    session.add(ManagedPlaylist(
        kind="suggestions", vibe_id=None, plex_rating_key=rk,
        composer_name="Composer · Suggestions",
        last_pushed_at=_BASE.isoformat(), track_count=0,
    ))
    session.commit()


def _creds(session):
    from app.services.settings_service import save_setting

    save_setting(
        session=session, service_name="plex",
        url="http://localhost:32400", credential="test-token",
    )


def _migration_row(session):
    from app.models.vibe import MigrationLog
    from app.services.suggestions_service import (
        PHASE_10_SONG_DEDUPE_MIGRATION_ID,
    )

    session.expire_all()
    return session.exec(
        select(MigrationLog).where(
            MigrationLog.phase_id == PHASE_10_SONG_DEDUPE_MIGRATION_ID
        )
    ).first()


# ---------------------------------------------------------------------------
# SUGG-17 — remove_rated_song_from_queue
# ---------------------------------------------------------------------------


class TestRemoveRatedSongFromQueue:
    def _seed(self, db):
        _track(db, "rk-rated", "Artist", "Song", rating=10.0)
        a = _track(db, "rk-copy-a", "Artist", "Song")
        b = _track(db, "rk-copy-b", "Artist", "Song")
        other = _track(db, "rk-other", "Artist", "Other Song")
        _queue(db, a, 1)
        _queue(db, b, 2)
        _queue(db, other, 3)

    def test_removes_sibling_copies_and_refills(self, db, mocks):
        from app.services.suggestions_service import remove_rated_song_from_queue

        plex, refill = mocks
        self._seed(db)
        _managed(db)
        _creds(db)

        n = _run_async(remove_rated_song_from_queue("rk-rated"))

        assert n == 2
        assert _mirror_rks(db) == ["rk-other"]
        plex.assert_awaited_once()
        assert sorted(plex.await_args.args[3]) == ["rk-copy-a", "rk-copy-b"]
        assert plex.await_args.args[2] == "999"
        refill.assert_awaited_once()

    def test_rated_track_itself_removed(self, db, mocks):
        from app.services.suggestions_service import remove_rated_song_from_queue

        rated = _track(db, "rk-rated", "Artist", "Song", rating=10.0)
        other = _track(db, "rk-other", "B", "X")
        _queue(db, rated, 1)
        _queue(db, other, 2)
        _managed(db)

        assert _run_async(remove_rated_song_from_queue("rk-rated")) == 1
        assert _mirror_rks(db) == ["rk-other"]

    def test_song_key_case_and_whitespace_insensitive(self, db, mocks):
        from app.services.suggestions_service import remove_rated_song_from_queue

        _track(db, "rk-rated", "  ARTIST ", "song", rating=10.0)
        copy = _track(db, "rk-copy", "Artist", "Song ")
        _queue(db, copy, 1)
        _managed(db)

        assert _run_async(remove_rated_song_from_queue("rk-rated")) == 1
        assert _mirror_rks(db) == []

    def test_no_match_returns_zero_without_plex(self, db, mocks):
        from app.services.suggestions_service import remove_rated_song_from_queue

        plex, refill = mocks
        _track(db, "rk-rated", "Artist", "Song", rating=10.0)
        other = _track(db, "rk-other", "B", "X")
        _queue(db, other, 1)
        _managed(db)

        assert _run_async(remove_rated_song_from_queue("rk-rated")) == 0
        assert _mirror_rks(db) == ["rk-other"]
        plex.assert_not_awaited()
        refill.assert_not_awaited()

    def test_unknown_or_empty_rating_key(self, db, mocks):
        from app.services.suggestions_service import remove_rated_song_from_queue

        plex, _ = mocks
        assert _run_async(remove_rated_song_from_queue("")) == 0
        assert _run_async(remove_rated_song_from_queue("nope")) == 0
        plex.assert_not_awaited()

    @pytest.mark.parametrize("exc", [
        RuntimeError("boom"),
        Exception("(404) not_found; playlist gone"),
    ])
    def test_plex_failure_still_commits_db(self, db, mocks, exc):
        from app.services.suggestions_service import remove_rated_song_from_queue

        plex, refill = mocks
        plex.side_effect = exc
        self._seed(db)
        _managed(db)
        _creds(db)

        assert _run_async(remove_rated_song_from_queue("rk-rated")) == 2
        assert _mirror_rks(db) == ["rk-other"]
        refill.assert_awaited_once()

    def test_plex_notfound_exception_type(self, db, mocks):
        from plexapi.exceptions import NotFound

        from app.services.suggestions_service import remove_rated_song_from_queue

        plex, _ = mocks
        plex.side_effect = NotFound("gone")
        self._seed(db)
        _managed(db)
        _creds(db)

        assert _run_async(remove_rated_song_from_queue("rk-rated")) == 2
        assert _mirror_rks(db) == ["rk-other"]

    @pytest.mark.parametrize("managed_rk", [None, ""])
    def test_no_or_deferred_playlist_skips_plex(self, db, mocks, managed_rk):
        from app.services.suggestions_service import remove_rated_song_from_queue

        plex, _ = mocks
        self._seed(db)
        if managed_rk is not None:
            _managed(db, managed_rk)

        assert _run_async(remove_rated_song_from_queue("rk-rated")) == 2
        assert _mirror_rks(db) == ["rk-other"]
        plex.assert_not_awaited()


# ---------------------------------------------------------------------------
# SUGG-18 — run_phase_10_suggestions_song_dedupe
# ---------------------------------------------------------------------------


class TestPhase10SongDedupeMigration:
    def _seed(self, db):
        x1 = _track(db, "rk-x1", "Artist X", "Song X")
        x2 = _track(db, "rk-x2", "artist x", "SONG X ")
        y = _track(db, "rk-y", "Artist Y", "Song Y")
        _track(db, "rk-y-rated", "Artist Y", "Song Y", rating=10.0)
        z = _track(db, "rk-z", "Artist Z", "Song Z")
        # Insert newer copy first so oldest is decided by added_at, not id.
        _queue(db, x2, 5)
        _queue(db, x1, 1)
        _queue(db, y, 2)
        _queue(db, z, 3)

    def test_removes_rated_and_duplicates_and_stamps(self, db, mocks):
        from app.services.suggestions_service import (
            run_phase_10_suggestions_song_dedupe,
        )

        plex, refill = mocks
        self._seed(db)
        _managed(db)
        _creds(db)

        _run_async(run_phase_10_suggestions_song_dedupe())

        assert _mirror_rks(db) == ["rk-x1", "rk-z"]
        plex.assert_awaited_once()
        assert sorted(plex.await_args.args[3]) == ["rk-x2", "rk-y"]
        refill.assert_not_awaited()
        row = _migration_row(db)
        assert row is not None and row.completed_at is not None

    def test_second_run_is_noop(self, db, mocks):
        from app.services.suggestions_service import (
            run_phase_10_suggestions_song_dedupe,
        )

        plex, _ = mocks
        self._seed(db)
        _managed(db)
        _creds(db)

        _run_async(run_phase_10_suggestions_song_dedupe())
        plex.reset_mock()
        # New violation after the stamp must be left alone (gate closed).
        dup = _track(db, "rk-z2", "Artist Z", "Song Z")
        _queue(db, dup, 9)

        _run_async(run_phase_10_suggestions_song_dedupe())

        plex.assert_not_awaited()
        assert "rk-z2" in _mirror_rks(db)

    def test_plex_failure_still_stamps(self, db, mocks):
        from app.services.suggestions_service import (
            run_phase_10_suggestions_song_dedupe,
        )

        plex, _ = mocks
        plex.side_effect = RuntimeError("plex down")
        self._seed(db)
        _managed(db)
        _creds(db)

        _run_async(run_phase_10_suggestions_song_dedupe())

        assert _mirror_rks(db) == ["rk-x1", "rk-z"]
        row = _migration_row(db)
        assert row is not None and row.completed_at is not None

    def test_db_failure_leaves_gate_open(self, db, mocks, monkeypatch):
        from app.services import suggestions_service

        def _boom():
            raise RuntimeError("db locked")

        monkeypatch.setattr(
            suggestions_service, "_delete_mirror_song_violations_sync", _boom,
        )
        self._seed(db)

        _run_async(suggestions_service.run_phase_10_suggestions_song_dedupe())

        row = _migration_row(db)
        assert row is not None
        assert row.completed_at is None

    def test_empty_mirror_stamps_without_plex(self, db, mocks):
        from app.services.suggestions_service import (
            run_phase_10_suggestions_song_dedupe,
        )

        plex, _ = mocks
        _run_async(run_phase_10_suggestions_song_dedupe())
        plex.assert_not_awaited()
        row = _migration_row(db)
        assert row is not None and row.completed_at is not None


# ---------------------------------------------------------------------------
# SUGG-17 — rating hook wiring (event_handlers.handle_rating_changed)
# ---------------------------------------------------------------------------


@pytest.fixture
def isolate_rating_hooks(monkeypatch):
    """Silence the other rating hooks so only the Phase 10 hook is exercised;
    returns the monkeypatched remove_rated_song_from_queue mock."""
    from app.services import suggestions_service

    monkeypatch.setattr("app.services.vibe_service.slot_track", AsyncMock())
    monkeypatch.setattr("app.services.vibe_service.unslot_track", AsyncMock())
    monkeypatch.setattr(
        "app.services.taste_profile_service.maybe_recompute_after_rating_change",
        AsyncMock(),
    )
    monkeypatch.setattr(
        suggestions_service, "handle_artist_rating_recovery", AsyncMock(),
    )
    remove = AsyncMock(return_value=0)
    monkeypatch.setattr(
        suggestions_service, "remove_rated_song_from_queue", remove,
    )
    return remove


def _rating_event(rk: str, rating):
    from app.models.events import RatingChangedEvent

    return RatingChangedEvent(
        plex_rating_key=rk, new_rating=rating, source="webhook",
        received_at=datetime.now(timezone.utc).isoformat(),
    )


class TestRatingHookWiring:
    def test_positive_rating_calls_remove_once(self, db, isolate_rating_hooks):
        from app.services.event_handlers import handle_rating_changed

        _track(db, "rk-1", "A", "T")
        _run_async(handle_rating_changed(_rating_event("rk-1", 10.0)))
        isolate_rating_hooks.assert_awaited_once_with("rk-1")

    @pytest.mark.parametrize("rating", [0, None])
    def test_cleared_rating_does_not_call_remove(
        self, db, isolate_rating_hooks, rating,
    ):
        from app.services.event_handlers import handle_rating_changed

        _track(db, "rk-1", "A", "T")
        _run_async(handle_rating_changed(_rating_event("rk-1", rating)))
        isolate_rating_hooks.assert_not_awaited()

    def test_hook_failure_does_not_break_rating_update(
        self, db, isolate_rating_hooks,
    ):
        from app.models.track import Track
        from app.services.event_handlers import handle_rating_changed

        isolate_rating_hooks.side_effect = RuntimeError("boom")
        _track(db, "rk-1", "A", "T")

        _run_async(handle_rating_changed(_rating_event("rk-1", 10.0)))

        db.expire_all()
        t = db.exec(select(Track).where(Track.plex_rating_key == "rk-1")).one()
        assert t.user_rating == 10.0


# ---------------------------------------------------------------------------
# SUGG-18 — lifespan ordering in app/main.py
# ---------------------------------------------------------------------------


def test_main_lifespan_runs_dedupe_after_8_3_before_event_bus():
    src = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text()
    i_83 = src.index("await run_phase_08_3_trim_suggestions_mirror_to_target()")
    i_10 = src.index("await run_phase_10_suggestions_song_dedupe()")
    i_bus = src.index("get_event_bus()\n", i_83)
    assert i_83 < i_10 < i_bus
