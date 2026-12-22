"""Phase 7 Plan 01 Task 1 — Tests for app/services/suggestions_service.py.

Covers the SuggestionsMirror schema, bootstrap idempotency, drain-from-mirror
helper, threshold refill gate, and the static AST check that every
``Session(get_engine())`` block lives inside a ``_*_sync`` helper.

Tests do NOT exercise real Plex (every PlexAPI call is wrapped in
asyncio.to_thread per Phase 5 D-09; mocking happens at the
``app.services.suggestions_service`` module layer or at
``app.services.plex_playlist_service`` for the bootstrap path per the plan).

Phase 7.1 D-D1: the legacy LLM-ranking section
(refill_suggestions_queue / SuggestionRankingPick / SuggestionRankingResponse /
build_suggestions_ranking_*_prompt / _validate_picks / _build_shortlist_sync /
SUGGESTIONS_RANK_MAX_TOKENS) was deleted. The
``TestSuggestionsRankMaxTokensHotfix260514E6w`` regression class was removed
alongside the constant it pinned. The new ``TestRefillMirrorSql`` class
exercises the pure-SQL replacement (zero LLM calls, free, instant).
"""
from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Generator
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, select


def _run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture
def db_phase7(test_engine) -> Generator[Session, None, None]:
    """Create Phase 5/6/7 tables and yield a session."""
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
def reset_suggestions_state():
    """Phase 5 D-08 — reset module-level singleton between tests."""
    try:
        from app.services import suggestions_service
        suggestions_service._status = suggestions_service.SuggestionsServiceStatus()
    except (ImportError, AttributeError):
        pass
    yield
    try:
        from app.services import suggestions_service
        suggestions_service._status = suggestions_service.SuggestionsServiceStatus()
    except (ImportError, AttributeError):
        pass


# ---------------------------------------------------------------------------
# Schema tests — SuggestionsMirror table + columns + UNIQUE constraint
# ---------------------------------------------------------------------------


class TestSuggestionsMirrorTable:
    def test_suggestions_mirror_table_created(self, db_phase7, test_engine):
        """init_db's create_all registers the suggestionsmirror table with
        expected columns + types. Verified via PRAGMA table_info."""
        conn = test_engine.raw_connection()
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(suggestionsmirror)")
            rows = cursor.fetchall()
        finally:
            conn.close()

        # PRAGMA table_info returns (cid, name, type, notnull, dflt_value, pk)
        by_name = {r[1]: r[2].upper() for r in rows}
        # SQLite stores SQLModel ``str`` columns as VARCHAR (no length affinity
        # distinction from TEXT); SQLModel ``Optional[float]`` lands as FLOAT
        # which SQLite treats as REAL via type affinity.
        TEXT_TYPES = {"TEXT", "VARCHAR"}
        INT_TYPES = {"INTEGER", "INT"}
        REAL_TYPES = {"REAL", "FLOAT", "DOUBLE"}
        assert "track_id" in by_name and by_name["track_id"] in INT_TYPES
        assert "position" in by_name and by_name["position"] in INT_TYPES
        assert "added_at" in by_name and by_name["added_at"] in TEXT_TYPES
        assert "rationale" in by_name and by_name["rationale"] in TEXT_TYPES
        assert "vibe_id" in by_name and by_name["vibe_id"] in INT_TYPES
        assert "score" in by_name and by_name["score"] in REAL_TYPES

    def test_suggestions_mirror_track_id_unique(self, db_phase7):
        """UNIQUE(track_id) — inserting two rows with the same track_id raises
        IntegrityError."""
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track

        track = Track(plex_rating_key="42", title="X", artist="Y")
        db_phase7.add(track)
        db_phase7.commit()
        db_phase7.refresh(track)

        db_phase7.add(
            SuggestionsMirror(
                track_id=track.id,
                position=0,
                added_at=datetime.now(timezone.utc).isoformat(),
            )
        )
        db_phase7.commit()

        # Second insert with same track_id must violate UNIQUE constraint.
        db_phase7.add(
            SuggestionsMirror(
                track_id=track.id,
                position=1,
                added_at=datetime.now(timezone.utc).isoformat(),
            )
        )
        with pytest.raises(IntegrityError):
            db_phase7.commit()
        db_phase7.rollback()


# ---------------------------------------------------------------------------
# bootstrap_suggestions_queue tests
#
# DEVIATION (Rule 3): the plan's example asks for
# ``await create_playlist(SUGGESTIONS_PLAYLIST_NAME, [])`` — the real
# ``plex_playlist_service.create_playlist`` requires 5 args (plex_url,
# plex_token, name, rating_keys, vibe_id=None) AND raises ValueError on empty
# rating_keys (PlexAPI rejects empty playlists with BadRequest). Plan 01 has
# no seed tracks to pass, so we defer the actual Plex playlist creation to
# Plan 02's first refill. The bootstrap registers the ManagedPlaylist row
# with ``plex_rating_key=""`` sentinel — Plan 02 creates the Plex playlist
# on first seeding and updates the row. Tests assert the row exists with
# kind="suggestions" + composer_name="Composer · Suggestions"; the sentinel
# rating-key is verified in test_bootstrap_uses_deferred_sentinel.
# ---------------------------------------------------------------------------


class TestBootstrapSuggestionsQueue:
    def test_bootstrap_creates_managed_playlist_row(self, db_phase7):
        """A single ManagedPlaylist(kind='suggestions') row is created with the
        Composer · Suggestions composer_name on bootstrap.
        """
        from app.services.suggestions_service import bootstrap_suggestions_queue
        from app.models.vibe import ManagedPlaylist

        _run_async(bootstrap_suggestions_queue())

        rows = db_phase7.exec(
            select(ManagedPlaylist).where(ManagedPlaylist.kind == "suggestions")
        ).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.kind == "suggestions"
        assert row.composer_name == "Composer · Suggestions"
        assert row.vibe_id is None
        assert row.track_count == 0

    def test_bootstrap_uses_deferred_sentinel(self, db_phase7):
        """Plan 01 deviation (documented in SUMMARY): empty plex_rating_key
        sentinel signals 'Plex playlist not yet created'; Plan 02's first
        refill creates the Plex playlist and updates this field.
        """
        from app.services.suggestions_service import bootstrap_suggestions_queue
        from app.models.vibe import ManagedPlaylist

        _run_async(bootstrap_suggestions_queue())

        row = db_phase7.exec(
            select(ManagedPlaylist).where(ManagedPlaylist.kind == "suggestions")
        ).first()
        assert row is not None
        assert row.plex_rating_key == ""  # sentinel

    def test_bootstrap_is_idempotent_via_existing_managed_playlist_check(
        self, db_phase7
    ):
        """A second bootstrap call on an already-bootstrapped install is a
        no-op: short-circuits on the existing ManagedPlaylist(kind=suggestions)
        row, never touches Plex, never inserts a second row.
        """
        from app.services.suggestions_service import bootstrap_suggestions_queue
        from app.models.vibe import ManagedPlaylist

        # Pre-seed a ManagedPlaylist row.
        db_phase7.add(
            ManagedPlaylist(
                kind="suggestions",
                vibe_id=None,
                plex_rating_key="pre-existing-rk",
                composer_name="Composer · Suggestions",
                last_pushed_at=datetime.now(timezone.utc).isoformat(),
                track_count=0,
            )
        )
        db_phase7.commit()

        # Patch any Plex side-effect to RAISE; if bootstrap takes the
        # short-circuit path, this never fires.
        with patch(
            "app.services.suggestions_service._create_plex_suggestions_playlist",
            new=AsyncMock(side_effect=RuntimeError("must not be called")),
        ):
            _run_async(bootstrap_suggestions_queue())

        rows = db_phase7.exec(
            select(ManagedPlaylist).where(ManagedPlaylist.kind == "suggestions")
        ).all()
        assert len(rows) == 1
        assert rows[0].plex_rating_key == "pre-existing-rk"


# ---------------------------------------------------------------------------
# drain_track_from_mirror tests
# ---------------------------------------------------------------------------


class TestDrainTrackFromMirror:
    def test_drain_removes_existing_member(self, db_phase7):
        """Drain returns True and removes the row when the track is in mirror."""
        from app.services.suggestions_service import drain_track_from_mirror
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track

        track = Track(plex_rating_key="42", title="X", artist="Y")
        db_phase7.add(track)
        db_phase7.commit()
        db_phase7.refresh(track)

        db_phase7.add(
            SuggestionsMirror(
                track_id=track.id,
                position=0,
                added_at=datetime.now(timezone.utc).isoformat(),
            )
        )
        db_phase7.commit()

        result = _run_async(drain_track_from_mirror("42"))
        assert result is True

        remaining = db_phase7.exec(
            select(SuggestionsMirror).where(SuggestionsMirror.track_id == track.id)
        ).all()
        assert len(remaining) == 0

    def test_drain_returns_false_when_not_in_mirror(self, db_phase7):
        """No-op + returns False when the played track was not in the mirror."""
        from app.services.suggestions_service import drain_track_from_mirror
        from app.models.track import Track

        track = Track(plex_rating_key="42", title="X", artist="Y")
        db_phase7.add(track)
        db_phase7.commit()

        result = _run_async(drain_track_from_mirror("42"))
        assert result is False

    def test_drain_with_empty_rating_key_returns_false(self, db_phase7):
        from app.services.suggestions_service import drain_track_from_mirror

        assert _run_async(drain_track_from_mirror("")) is False


# ---------------------------------------------------------------------------
# maybe_schedule_refill tests
# ---------------------------------------------------------------------------


class TestMaybeScheduleRefill:
    """Phase 7.1 SUGG-12 — maybe_schedule_refill now delegates to
    ``refill_mirror_sql`` (pure SQL; no LLM, no cost breaker). The public
    symbol ``maybe_schedule_refill`` is preserved for monkeypatch stability
    in existing test sites (~6 sites in test_event_handlers.py).
    """

    def test_awaits_refill_when_below_target(self, db_phase7):
        """Phase 7.1: when deficit > 0, refill_mirror_sql is awaited."""
        from unittest.mock import AsyncMock
        from app.services import suggestions_service

        original = suggestions_service.refill_mirror_sql
        mock_refill = AsyncMock(return_value=None)
        suggestions_service.refill_mirror_sql = mock_refill
        try:
            deficit = _run_async(suggestions_service.maybe_schedule_refill())
        finally:
            suggestions_service.refill_mirror_sql = original
        assert deficit == suggestions_service.SUGGESTIONS_TARGET_SIZE
        mock_refill.assert_awaited_once()

    def test_returns_zero_when_at_target(self, db_phase7):
        """Phase 7.1: when mirror size >= target, refill_mirror_sql is
        NOT awaited (deficit == 0 short-circuit)."""
        from unittest.mock import AsyncMock
        from app.services import suggestions_service
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track

        for i in range(suggestions_service.SUGGESTIONS_TARGET_SIZE):
            t = Track(plex_rating_key=str(100 + i), title=f"T{i}", artist="A")
            db_phase7.add(t)
        db_phase7.commit()
        tracks = db_phase7.exec(select(Track)).all()
        for idx, t in enumerate(tracks):
            db_phase7.add(
                SuggestionsMirror(
                    track_id=t.id,
                    position=idx,
                    added_at=datetime.now(timezone.utc).isoformat(),
                )
            )
        db_phase7.commit()

        original = suggestions_service.refill_mirror_sql
        mock_refill = AsyncMock(return_value=None)
        suggestions_service.refill_mirror_sql = mock_refill
        try:
            deficit = _run_async(suggestions_service.maybe_schedule_refill())
        finally:
            suggestions_service.refill_mirror_sql = original
        assert deficit == 0
        mock_refill.assert_not_called()

    def test_custom_target(self, db_phase7):
        from unittest.mock import AsyncMock
        from app.services import suggestions_service

        original = suggestions_service.refill_mirror_sql
        mock_refill = AsyncMock(return_value=None)
        suggestions_service.refill_mirror_sql = mock_refill
        try:
            deficit = _run_async(
                suggestions_service.maybe_schedule_refill(target=10)
            )
        finally:
            suggestions_service.refill_mirror_sql = original
        assert deficit == 10
        mock_refill.assert_awaited_once()


# ---------------------------------------------------------------------------
# AST: every Session(get_engine()) lives inside a _*_sync helper.
# Phase 5 D-09 / Plan 07-01 must_haves[5].
# ---------------------------------------------------------------------------


class TestSuggestionsServiceAstShape:
    def test_bootstrap_called_inside_asyncio_to_thread_for_db_writes(self):
        """Every ``Session(get_engine())`` block in suggestions_service.py
        lives inside a sync ``_*_sync`` helper that is called via
        ``asyncio.to_thread`` (mirrors event_handlers.py pattern).
        """
        path = (
            Path(__file__).parent.parent
            / "app"
            / "services"
            / "suggestions_service.py"
        )
        source = path.read_text()
        tree = ast.parse(source)

        # Walk module-level function definitions. For each Call to
        # ``Session(get_engine())`` somewhere in the file, assert the
        # enclosing function name matches the ``_*_sync`` pattern.
        violations: list[str] = []

        def find_session_calls(node: ast.AST, enclosing_func_name: str) -> None:
            for child in ast.walk(node):
                if not isinstance(child, ast.Call):
                    continue
                f = child.func
                # Match Session(get_engine())
                is_session = (
                    (isinstance(f, ast.Name) and f.id == "Session")
                    or (isinstance(f, ast.Attribute) and f.attr == "Session")
                )
                if not is_session:
                    continue
                if not enclosing_func_name.endswith("_sync"):
                    violations.append(
                        f"Session(get_engine()) inside {enclosing_func_name!r} "
                        f"— must live in a _*_sync helper"
                    )

        for top in ast.iter_child_nodes(tree):
            if isinstance(top, ast.FunctionDef):
                find_session_calls(top, top.name)
            elif isinstance(top, ast.AsyncFunctionDef):
                # async functions MUST NOT directly hold Session blocks.
                find_session_calls(top, top.name)

        assert violations == [], (
            "Phase 5 D-09 violation in suggestions_service.py:\n"
            + "\n".join(violations)
        )


# ---------------------------------------------------------------------------
# Phase 7.1 SUGG-12 — refill_mirror_sql: pure SQL-driven refill (replaces
# refill_suggestions_queue / refill_suggestions_for_vibe LLM bodies).
# Free, instant, no LLM tokens consumed. Cross-vibe pool weighted by
# library share (Vibe.is_active = 1 only); top-N closest-by-distance
# per vibe with light randomization for variety.
# ---------------------------------------------------------------------------


def _seed_vibe(
    session, name: str, *, is_active: bool = True, vibe_id: int = None,
):
    """Helper: insert one Vibe with reasonable defaults."""
    from app.models.vibe import Vibe

    v = Vibe(
        id=vibe_id,
        name=name,
        description=f"{name} description",
        centroid_energy=0.5,
        centroid_tempo=120.0,
        centroid_danceability=0.5,
        centroid_valence=0.5,
        spread_energy=0.1,
        spread_tempo=20.0,
        spread_danceability=0.1,
        spread_valence=0.1,
        created_at=datetime.now(timezone.utc).isoformat(),
        is_active=is_active,
    )
    session.add(v)
    session.commit()
    session.refresh(v)
    return v


def _seed_track_with_vibe(
    session, vibe_id: int, *, rk: str, distance: float = 0.5,
    artist: str = "ArtistA", title: str = None,
):
    """Helper: seed a Track + a TrackVibe row."""
    from app.models.track import Track
    from app.models.vibe import TrackVibe

    t = Track(
        plex_rating_key=rk,
        title=title or f"Title {rk}",
        artist=artist,
        energy=0.5, tempo=120.0, danceability=0.5, valence=0.5,
    )
    session.add(t)
    session.commit()
    session.refresh(t)
    session.add(TrackVibe(
        track_id=t.id, vibe_id=vibe_id, distance=distance,
        assigned_at=datetime.now(timezone.utc).isoformat(),
        assigned_by="cluster",
    ))
    session.commit()
    return t


def _seed_managed_suggestions(session, *, plex_rating_key: str = "") -> None:
    """Helper: seed the ManagedPlaylist(kind='suggestions') row that the
    refill Plex push branch expects. Default sentinel rating_key forces
    the "deferred materialization" branch.
    """
    from app.models.vibe import ManagedPlaylist

    session.add(ManagedPlaylist(
        kind="suggestions",
        vibe_id=None,
        plex_rating_key=plex_rating_key,
        composer_name="Composer · Suggestions",
        last_pushed_at=datetime.now(timezone.utc).isoformat(),
        track_count=0,
    ))
    session.commit()


def _seed_plex_creds(session) -> None:
    """Helper: seed Plex ServiceConfig + encrypted token so
    _read_plex_creds_sync returns non-empty creds.
    """
    from app.services.settings_service import save_setting

    save_setting(
        session=session,
        service_name="plex",
        url="http://localhost:32400",
        credential="test-token",
    )


class TestRefillMirrorSql:
    """Phase 7.1 SUGG-12 — pure-SQL refill against TrackVibe.distance."""

    def test_zero_llm_calls(self, db_phase7):
        """Bedrock proof: refill_mirror_sql does NOT instantiate or call
        AnthropicClient. _get_anthropic_client is patched to raise — the
        call must succeed (no LLM activity).
        """
        from unittest.mock import patch
        from app.services import suggestions_service
        from app.models.suggestions import SuggestionsMirror

        _seed_managed_suggestions(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        for i in range(5):
            _seed_track_with_vibe(
                db_phase7, v.id, rk=f"rk-{i}", distance=0.1 * i,
            )

        with patch.object(
            suggestions_service, "_get_anthropic_client",
            side_effect=RuntimeError("MUST NOT BE CALLED"),
        ):
            result = _run_async(
                suggestions_service.refill_mirror_sql(target=3)
            )

        assert result.picks_made == 3
        rows = db_phase7.exec(select(SuggestionsMirror)).all()
        assert len(rows) == 3

    def test_picks_proportional_to_vibe_share(self, db_phase7):
        """D-B1 — allocation proportional to library share per ACTIVE vibe."""
        from app.services import suggestions_service
        from app.models.suggestions import SuggestionsMirror

        _seed_managed_suggestions(db_phase7)
        v_a = _seed_vibe(db_phase7, "A")
        v_b = _seed_vibe(db_phase7, "B")
        # 80 tracks on vibe_a, 20 on vibe_b → 80/20 split for target=10
        for i in range(80):
            _seed_track_with_vibe(
                db_phase7, v_a.id, rk=f"a-{i}", distance=0.1 + i * 0.001,
            )
        for i in range(20):
            _seed_track_with_vibe(
                db_phase7, v_b.id, rk=f"b-{i}", distance=0.1 + i * 0.001,
            )

        _run_async(suggestions_service.refill_mirror_sql(target=10))

        rows = db_phase7.exec(select(SuggestionsMirror)).all()
        from_a = sum(1 for r in rows if r.vibe_id == v_a.id)
        from_b = sum(1 for r in rows if r.vibe_id == v_b.id)
        assert from_a + from_b == 10
        # 80/20 share → ~8 from A, ~2 from B (±1 for rounding).
        assert 7 <= from_a <= 9
        assert 1 <= from_b <= 3

    def test_excludes_in_mirror_and_recent_history(self, db_phase7):
        """Tracks already in the mirror or surfaced within 14 days are NOT
        picked even if they're in the top-N.
        """
        from datetime import timedelta
        from app.services import suggestions_service
        from app.models.suggestions import (
            SuggestionHistory, SuggestionsMirror,
        )

        _seed_managed_suggestions(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        tracks = []
        for i in range(5):
            tracks.append(_seed_track_with_vibe(
                db_phase7, v.id, rk=f"rk-{i}", distance=0.1 * i,
            ))

        # Put tracks[0] in the mirror.
        db_phase7.add(SuggestionsMirror(
            track_id=tracks[0].id, position=0,
            added_at=datetime.now(timezone.utc).isoformat(),
        ))
        # Put tracks[1] in 14-day history.
        db_phase7.add(SuggestionHistory(
            track_id=tracks[1].id,
            surfaced_at=(
                datetime.now(timezone.utc) - timedelta(days=7)
            ).isoformat(),
            refill_id=999,
        ))
        db_phase7.commit()

        _run_async(suggestions_service.refill_mirror_sql(target=5))

        rows = db_phase7.exec(select(SuggestionsMirror)).all()
        picked_ids = {r.track_id for r in rows}
        # tracks[0] was pre-seeded; tracks[1] is in recent history.
        assert tracks[1].id not in picked_ids
        # tracks[2-4] should be picked.
        assert tracks[2].id in picked_ids
        assert tracks[3].id in picked_ids
        assert tracks[4].id in picked_ids

    def test_excludes_hard_negative_artist_and_track(self, db_phase7):
        """hard_track / hard_artist (recovery_pending=True) excluded."""
        from app.services import suggestions_service
        from app.models.suggestions import (
            NegativeSignal, SuggestionsMirror,
        )

        _seed_managed_suggestions(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        t0 = _seed_track_with_vibe(
            db_phase7, v.id, rk="rk-0", distance=0.1, artist="HardArtist",
        )
        t1 = _seed_track_with_vibe(
            db_phase7, v.id, rk="rk-1", distance=0.2, artist="OK",
        )
        t2 = _seed_track_with_vibe(
            db_phase7, v.id, rk="rk-2", distance=0.3, artist="HardArtist",
        )
        t3 = _seed_track_with_vibe(
            db_phase7, v.id, rk="rk-3", distance=0.4, artist="HardTrackArtist",
        )

        # Mark t3 as hard_track; mark artist "HardArtist" as hard_artist.
        db_phase7.add(NegativeSignal(
            track_id=t3.id, signal_type="hard_track",
            created_at=datetime.now(timezone.utc).isoformat(),
        ))
        db_phase7.add(NegativeSignal(
            artist="HardArtist", signal_type="hard_artist",
            created_at=datetime.now(timezone.utc).isoformat(),
            recovery_pending=True,
        ))
        db_phase7.commit()

        _run_async(suggestions_service.refill_mirror_sql(target=5))

        rows = db_phase7.exec(select(SuggestionsMirror)).all()
        picked = {r.track_id for r in rows}
        assert t0.id not in picked  # hard_artist
        assert t1.id in picked      # OK
        assert t2.id not in picked  # hard_artist
        assert t3.id not in picked  # hard_track

    def test_excludes_archived_vibes_from_pool_weights(self, db_phase7):
        """Blocker #7: archived vibes contribute zero weight."""
        from app.services.suggestions_service import (
            _read_vibe_pool_weights_sync,
        )

        v_act = _seed_vibe(db_phase7, "active", is_active=True)
        v_arc = _seed_vibe(db_phase7, "archived", is_active=False)
        # 30 tracks on active, 70 on archived (intentionally inverted).
        for i in range(30):
            _seed_track_with_vibe(
                db_phase7, v_act.id, rk=f"act-{i}", distance=0.1,
            )
        for i in range(70):
            _seed_track_with_vibe(
                db_phase7, v_arc.id, rk=f"arc-{i}", distance=0.1,
            )

        weights = _read_vibe_pool_weights_sync()
        assert len(weights) == 1
        assert weights[0][0] == v_act.id
        assert weights[0][1] == pytest.approx(1.0)

    def test_excludes_archived_vibe_members(self, db_phase7):
        """Blocker #7: _read_top_n_for_vibe_sync returns [] for archived."""
        from app.services.suggestions_service import (
            _read_top_n_for_vibe_sync,
        )

        v_arc = _seed_vibe(db_phase7, "archived", is_active=False)
        for i in range(5):
            _seed_track_with_vibe(
                db_phase7, v_arc.id, rk=f"arc-{i}", distance=0.1,
            )

        rows = _read_top_n_for_vibe_sync(v_arc.id)
        assert rows == []

    def test_create_then_archive_vibe_excludes_subsequent_picks(self, db_phase7):
        """Blocker #7 end-to-end: archive a vibe → next refill doesn't surface
        any of its tracks.
        """
        from app.services import suggestions_service
        from app.models.suggestions import SuggestionsMirror
        from app.models.vibe import Vibe

        _seed_managed_suggestions(db_phase7)
        v = _seed_vibe(db_phase7, "v1", is_active=True)
        tracks_v = [
            _seed_track_with_vibe(
                db_phase7, v.id, rk=f"v-{i}", distance=0.1,
            )
            for i in range(5)
        ]
        # Archive the vibe BEFORE the refill.
        v.is_active = False
        db_phase7.add(v)
        db_phase7.commit()

        _run_async(suggestions_service.refill_mirror_sql(target=5))

        rows = db_phase7.exec(select(SuggestionsMirror)).all()
        picked = {r.track_id for r in rows}
        # Zero archived-vibe tracks surfaced.
        for t in tracks_v:
            assert t.id not in picked

    def test_writes_refill_trigger_log_with_event_source(self, db_phase7):
        """RefillTriggerLog row inserted with event_source='sql_refill'."""
        from app.services import suggestions_service
        from app.models.suggestions import RefillTriggerLog

        _seed_managed_suggestions(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        for i in range(5):
            _seed_track_with_vibe(
                db_phase7, v.id, rk=f"rk-{i}", distance=0.1 * i,
            )

        _run_async(suggestions_service.refill_mirror_sql(target=3))

        log_rows = db_phase7.exec(select(RefillTriggerLog)).all()
        assert len(log_rows) == 1
        log = log_rows[0]
        assert log.event_source == "sql_refill"
        assert log.picks_made == 3
        assert log.cost_estimate_usd == 0.0
        assert log.breaker_tripped is False

    def test_first_call_materializes_plex_playlist(self, db_phase7):
        """When ManagedPlaylist.plex_rating_key is the empty sentinel,
        the refill calls _materialize_suggestions_plex_playlist(url, token, keys).
        """
        from unittest.mock import AsyncMock, patch
        from app.services import suggestions_service

        _seed_managed_suggestions(db_phase7, plex_rating_key="")
        _seed_plex_creds(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        for i in range(3):
            _seed_track_with_vibe(
                db_phase7, v.id, rk=f"rk-{i}", distance=0.1 * i,
            )

        materialize_mock = AsyncMock(return_value="new-rk-999")
        update_mock = AsyncMock(return_value=None)
        with patch.object(
            suggestions_service, "_materialize_suggestions_plex_playlist",
            new=materialize_mock,
        ), patch.object(
            suggestions_service, "update_playlist_items",
            new=update_mock,
        ):
            _run_async(suggestions_service.refill_mirror_sql(target=3))

        materialize_mock.assert_awaited_once()
        call_args = materialize_mock.await_args
        # THREE positional args: plex_url, plex_token, rating_keys.
        assert call_args.args[0] == "http://localhost:32400"
        assert call_args.args[1] == "test-token"
        rating_keys = call_args.args[2]
        assert isinstance(rating_keys, list)
        assert len(rating_keys) == 3
        # update_playlist_items must NOT have been called.
        update_mock.assert_not_awaited()

    def test_existing_playlist_calls_update_playlist_items(self, db_phase7):
        """When ManagedPlaylist.plex_rating_key is already set (e.g. '12345'),
        the refill calls update_playlist_items(url, token, '12345', keys).
        """
        from unittest.mock import AsyncMock, patch
        from app.services import suggestions_service

        _seed_managed_suggestions(db_phase7, plex_rating_key="12345")
        _seed_plex_creds(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        for i in range(3):
            _seed_track_with_vibe(
                db_phase7, v.id, rk=f"rk-{i}", distance=0.1 * i,
            )

        materialize_mock = AsyncMock(return_value=None)
        update_mock = AsyncMock(return_value=None)
        with patch.object(
            suggestions_service, "_materialize_suggestions_plex_playlist",
            new=materialize_mock,
        ), patch.object(
            suggestions_service, "update_playlist_items",
            new=update_mock,
        ):
            _run_async(suggestions_service.refill_mirror_sql(target=3))

        update_mock.assert_awaited_once()
        call_args = update_mock.await_args
        # FOUR positional args: url, token, rating_key, keys.
        assert call_args.args[0] == "http://localhost:32400"
        assert call_args.args[1] == "test-token"
        assert call_args.args[2] == "12345"
        rating_keys = call_args.args[3]
        assert isinstance(rating_keys, list)
        # _materialize_suggestions_plex_playlist must NOT have been called.
        materialize_mock.assert_not_awaited()

    def test_deficit_zero_short_circuits(self, db_phase7):
        """When the mirror is already at target, refill_mirror_sql returns
        immediately with picks_made=0 and writes no rows.
        """
        from app.services import suggestions_service
        from app.models.suggestions import (
            RefillTriggerLog, SuggestionsMirror,
        )
        from app.models.track import Track

        # Seed exactly target=30 mirror rows.
        for i in range(30):
            t = Track(plex_rating_key=str(1000 + i), title=f"T{i}", artist="A")
            db_phase7.add(t)
        db_phase7.commit()
        for idx, t in enumerate(db_phase7.exec(select(Track)).all()):
            db_phase7.add(SuggestionsMirror(
                track_id=t.id, position=idx,
                added_at=datetime.now(timezone.utc).isoformat(),
            ))
        db_phase7.commit()

        result = _run_async(suggestions_service.refill_mirror_sql(target=30))
        assert result.picks_made == 0
        rows = db_phase7.exec(select(SuggestionsMirror)).all()
        assert len(rows) == 30
        # No trigger log row when deficit==0 (the short-circuit returns
        # without inserting a log row).
        log_rows = db_phase7.exec(select(RefillTriggerLog)).all()
        assert len(log_rows) == 0


# ---------------------------------------------------------------------------
# 260517-nkt Task 1 — `_evict_oldest_mirror_rows_sync` unit tests.
#
# Helper purpose: discovery_call_weekly needs to cap the SuggestionsMirror
# at SUGGESTIONS_TARGET_SIZE BEFORE writing new picks. This helper evicts
# the oldest N rows and returns their corresponding Track.plex_rating_key
# values (oldest-first) so the caller can also remove them from the Plex
# playlist symmetrically. Ordering: sm.added_at ASC, sm.id ASC.
# ---------------------------------------------------------------------------


class TestEvictOldestMirrorRowsSync:
    """260517-nkt Task 1 — pure unit tests for the eviction SQL helper.

    No PlexAPI involvement; pure SQLite. Uses ``_count_mirror_rows_sync``
    as a side-effect probe per the established pattern in
    ``TestRefillMirrorSql`` above.
    """

    def _seed_track_and_mirror_row(
        self, session, *, rk: str, added_at: str,
    ):
        """Seed one Track + one SuggestionsMirror row pointing at it.

        Returns the resulting (Track, SuggestionsMirror) pair.
        """
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track

        t = Track(plex_rating_key=rk, title=f"Title {rk}", artist="A")
        session.add(t)
        session.commit()
        session.refresh(t)
        sm = SuggestionsMirror(
            track_id=t.id, position=0, added_at=added_at,
        )
        session.add(sm)
        session.commit()
        session.refresh(sm)
        return t, sm

    def test_evict_oldest_zero_or_negative_count_is_noop(self, db_phase7):
        """``evict_count <= 0`` is a guarded noop: nothing deleted, empty
        list returned, no DB mutation. Covers both 0 and negative input
        (the caller computes ``max(0, current + new - target)`` which can
        underflow to a negative if a future plan adds a different gate).
        """
        from app.services.suggestions_service import (
            _count_mirror_rows_sync, _evict_oldest_mirror_rows_sync,
        )

        for i in range(3):
            self._seed_track_and_mirror_row(
                db_phase7, rk=f"rk-{i}",
                added_at=f"2025-01-0{i + 1}T00:00:00+00:00",
            )
        assert _count_mirror_rows_sync() == 3

        assert _evict_oldest_mirror_rows_sync(0) == []
        assert _count_mirror_rows_sync() == 3

        assert _evict_oldest_mirror_rows_sync(-5) == []
        assert _count_mirror_rows_sync() == 3

    def test_evict_oldest_orders_by_added_at_then_id(self, db_phase7):
        """Ordering contract: ORDER BY sm.added_at ASC, sm.id ASC.

        Seed 5 rows with INTENTIONALLY mixed insertion order vs.
        ``added_at`` (so id order != added_at order). Eviction must use
        ``added_at`` as the primary key. Also seed two rows that share
        one ``added_at`` so the id-ASC tiebreaker can be exercised.
        """
        from app.services.suggestions_service import (
            _count_mirror_rows_sync, _evict_oldest_mirror_rows_sync,
        )
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track

        # Insertion order id -> added_at:
        #   id=1 -> 2025-01-05  (newest)
        #   id=2 -> 2025-01-01  (oldest)
        #   id=3 -> 2025-01-03
        #   id=4 -> 2025-01-02
        #   id=5 -> 2025-01-04
        added_for = {
            "tA": "2025-01-05T00:00:00+00:00",
            "tB": "2025-01-01T00:00:00+00:00",
            "tC": "2025-01-03T00:00:00+00:00",
            "tD": "2025-01-02T00:00:00+00:00",
            "tE": "2025-01-04T00:00:00+00:00",
        }
        for rk, added in added_for.items():
            self._seed_track_and_mirror_row(
                db_phase7, rk=rk, added_at=added,
            )
        assert _count_mirror_rows_sync() == 5

        # Evict 3 oldest → 2025-01-01, 2025-01-02, 2025-01-03 go away;
        # survivors are 2025-01-04 and 2025-01-05.
        _evict_oldest_mirror_rows_sync(3)
        assert _count_mirror_rows_sync() == 2
        remaining = db_phase7.exec(select(SuggestionsMirror)).all()
        survivor_added = {sm.added_at for sm in remaining}
        assert survivor_added == {
            "2025-01-04T00:00:00+00:00",
            "2025-01-05T00:00:00+00:00",
        }

        # Reset to exercise the id-ASC tiebreaker on shared added_at.
        # Drop and re-create the rows so we have a clean slate.
        for sm in db_phase7.exec(select(SuggestionsMirror)).all():
            db_phase7.delete(sm)
        for t in db_phase7.exec(select(Track)).all():
            db_phase7.delete(t)
        db_phase7.commit()
        assert _count_mirror_rows_sync() == 0

        shared = "2025-02-01T00:00:00+00:00"
        # Two rows share the shared added_at — lower id should be evicted
        # first.
        _, sm_lower = self._seed_track_and_mirror_row(
            db_phase7, rk="rk-lower", added_at=shared,
        )
        _, sm_higher = self._seed_track_and_mirror_row(
            db_phase7, rk="rk-higher", added_at=shared,
        )
        assert sm_lower.id < sm_higher.id  # sanity

        _evict_oldest_mirror_rows_sync(1)
        survivors = db_phase7.exec(select(SuggestionsMirror)).all()
        assert len(survivors) == 1
        assert survivors[0].id == sm_higher.id  # lower-id row evicted

    def test_evict_oldest_returns_plex_rating_keys_of_evicted_rows(
        self, db_phase7,
    ):
        """Return value contract: oldest-first list of Track.plex_rating_key
        for the rows that were evicted. Caller uses this list to drive the
        Plex removal call symmetrically with the SuggestionsMirror cap.
        """
        from app.services.suggestions_service import (
            _evict_oldest_mirror_rows_sync,
        )

        # 4 rows with strictly ascending added_at — A oldest, D newest.
        for rk, ts in [
            ("RK_A", "2025-03-01T00:00:00+00:00"),
            ("RK_B", "2025-03-02T00:00:00+00:00"),
            ("RK_C", "2025-03-03T00:00:00+00:00"),
            ("RK_D", "2025-03-04T00:00:00+00:00"),
        ]:
            self._seed_track_and_mirror_row(
                db_phase7, rk=rk, added_at=ts,
            )

        evicted = _evict_oldest_mirror_rows_sync(2)
        # Oldest-first: A, B. C and D survive.
        assert evicted == ["RK_A", "RK_B"]


# ---------------------------------------------------------------------------
# 260517-p2b Task 1 — Phase 8.3 one-shot startup mirror-trim migration tests.
#
# Lifespan-time, idempotent, MigrationLog-gated. Mirrors the
# `run_phase_08_2_discovery_dedupe_artist_name` shape byte-for-byte: in-flight
# marker on entry, success stamp on completion, completed_at left NULL on the
# outer-try failure path. Plex push failure has its own inner try/except so
# the DB-trim success stamp still fires (the DB trim is the loop-unstall
# win; Plex reconciles via weekly prune).
# ---------------------------------------------------------------------------


class TestPhase083TrimSuggestionsMirror:
    """260517-p2b — Phase 8.3 startup-trim migration.

    Pre-seeds SuggestionsMirror with N rows + ManagedPlaylist + Plex creds,
    monkeypatches ``remove_tracks_from_suggestions_playlist`` at the
    ``app.services.suggestions_service`` module layer (so the in-module
    reference is the one swapped), and drives
    ``run_phase_08_3_trim_suggestions_mirror_to_target`` via ``_run_async``.
    """

    def _seed_mirror_rows(self, session, n: int):
        """Seed n Track + SuggestionsMirror rows with strictly ascending
        ``added_at`` (oldest first). Returns the list of rating_keys in
        oldest-first order so tests can assert which keys were evicted.
        """
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track

        rating_keys: list[str] = []
        base = datetime.now(timezone.utc) - timedelta(minutes=n)
        for i in range(n):
            rk = f"rk-{i:03d}"
            t = Track(plex_rating_key=rk, title=f"Title {rk}", artist="A")
            session.add(t)
            session.commit()
            session.refresh(t)
            added_at = (base + timedelta(minutes=i)).isoformat()
            sm = SuggestionsMirror(
                track_id=t.id, position=i, added_at=added_at,
            )
            session.add(sm)
            session.commit()
            rating_keys.append(rk)
        return rating_keys

    def test_phase_08_3_trim_evicts_oldest_when_above_target(
        self, db_phase7, monkeypatch,
    ):
        """Pre-seed SUGGESTIONS_TARGET_SIZE + 9 SuggestionsMirror rows
        (mirror size > target) + managed playlist + Plex creds. Run
        migration. Expect:
          - 9 oldest rows evicted; mirror count == SUGGESTIONS_TARGET_SIZE
          - remove_tracks_from_suggestions_playlist called exactly once
            with rating_keys arg of length 9
          - MigrationLog stamped with completed_at not None
        """
        from app.models.vibe import MigrationLog
        from app.services import suggestions_service
        from app.services.suggestions_service import (
            PHASE_08_3_MIGRATION_ID,
            SUGGESTIONS_TARGET_SIZE,
            _count_mirror_rows_sync,
            run_phase_08_3_trim_suggestions_mirror_to_target,
        )

        rating_keys = self._seed_mirror_rows(
            db_phase7, SUGGESTIONS_TARGET_SIZE + 9,
        )
        _seed_managed_suggestions(db_phase7, plex_rating_key="999")
        _seed_plex_creds(db_phase7)
        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE + 9

        plex_mock = AsyncMock(return_value=SUGGESTIONS_TARGET_SIZE)
        monkeypatch.setattr(
            suggestions_service,
            "remove_tracks_from_suggestions_playlist",
            plex_mock,
        )

        _run_async(run_phase_08_3_trim_suggestions_mirror_to_target())

        # DB: mirror trimmed to target.
        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE, (
            "Mirror must be trimmed to SUGGESTIONS_TARGET_SIZE; "
            f"got {_count_mirror_rows_sync()}"
        )

        # The 9 OLDEST rating_keys (first 9 by insertion which == oldest
        # by added_at) are gone.
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track
        db_phase7.expire_all()
        surviving_rk = {
            row[0] for row in db_phase7.execute(
                select(Track.plex_rating_key).join(
                    SuggestionsMirror,
                    SuggestionsMirror.track_id == Track.id,
                )
            ).all()
        }
        evicted_expected = set(rating_keys[:9])
        surviving_expected = set(rating_keys[9:])
        assert surviving_rk == surviving_expected, (
            f"Survivors must be the newest SUGGESTIONS_TARGET_SIZE rating_keys; "
            f"got {sorted(surviving_rk)!r}, expected {sorted(surviving_expected)!r}"
        )
        assert not (surviving_rk & evicted_expected), (
            "Oldest 9 rating_keys must have been evicted"
        )

        # Plex push called exactly once with a 9-element rating_keys arg.
        assert plex_mock.await_count == 1, (
            f"Plex remove helper must be called once; got {plex_mock.await_count}"
        )
        # Signature is: (plex_url, plex_token, mp_rating_key, rating_keys_to_remove)
        # Inspect the rating_keys positional arg (index 3) — also accept kwarg form.
        call = plex_mock.await_args
        if call.args and len(call.args) >= 4:
            keys_arg = call.args[3]
        else:
            keys_arg = call.kwargs.get("rating_keys_to_remove")
        assert keys_arg is not None, (
            f"Plex remove helper called without rating_keys arg: {call!r}"
        )
        assert len(keys_arg) == 9, (
            f"rating_keys arg must have length 9 (evicted count); "
            f"got {len(keys_arg)}"
        )
        # Oldest-first ordering contract is enforced by _evict_oldest_mirror_rows_sync.
        assert list(keys_arg) == rating_keys[:9], (
            f"rating_keys must be oldest-first; got {list(keys_arg)!r}, "
            f"expected {rating_keys[:9]!r}"
        )

        # MigrationLog stamped.
        db_phase7.expire_all()
        log = db_phase7.exec(
            select(MigrationLog).where(
                MigrationLog.phase_id == PHASE_08_3_MIGRATION_ID
            )
        ).first()
        assert log is not None, "MigrationLog row must be created"
        assert log.completed_at is not None, (
            "completed_at must be stamped after a successful trim"
        )

    def test_phase_08_3_trim_noop_when_at_or_below_target(
        self, db_phase7, monkeypatch,
    ):
        """Pre-seed 25 rows (below target) + managed playlist + creds. Run.
        Expect:
          - mirror count unchanged at 25
          - Plex helper either not called, or called with empty rating_keys
          - MigrationLog stamped with completed_at not None
        """
        from app.models.vibe import MigrationLog
        from app.services import suggestions_service
        from app.services.suggestions_service import (
            PHASE_08_3_MIGRATION_ID,
            _count_mirror_rows_sync,
            run_phase_08_3_trim_suggestions_mirror_to_target,
        )

        self._seed_mirror_rows(db_phase7, 25)
        _seed_managed_suggestions(db_phase7, plex_rating_key="999")
        _seed_plex_creds(db_phase7)
        assert _count_mirror_rows_sync() == 25

        plex_mock = AsyncMock(return_value=25)
        monkeypatch.setattr(
            suggestions_service,
            "remove_tracks_from_suggestions_playlist",
            plex_mock,
        )

        _run_async(run_phase_08_3_trim_suggestions_mirror_to_target())

        assert _count_mirror_rows_sync() == 25, (
            f"Below-target mirror must be unchanged; got {_count_mirror_rows_sync()}"
        )

        # Acceptable: not called at all, OR called with empty rating_keys.
        if plex_mock.await_count > 0:
            call = plex_mock.await_args
            if call.args and len(call.args) >= 4:
                keys_arg = call.args[3]
            else:
                keys_arg = call.kwargs.get("rating_keys_to_remove", [])
            assert len(keys_arg) == 0, (
                "On no-op, if Plex helper is called, rating_keys must be empty; "
                f"got {list(keys_arg)!r}"
            )

        # Migration must still stamp completed_at — the no-op IS the result.
        db_phase7.expire_all()
        log = db_phase7.exec(
            select(MigrationLog).where(
                MigrationLog.phase_id == PHASE_08_3_MIGRATION_ID
            )
        ).first()
        assert log is not None and log.completed_at is not None, (
            "completed_at must be stamped even on a no-op trim"
        )

    def test_phase_08_3_trim_is_idempotent(
        self, db_phase7, monkeypatch,
    ):
        """Pre-seed SUGGESTIONS_TARGET_SIZE + 5 rows; run twice. After first run:
          - mirror count == SUGGESTIONS_TARGET_SIZE
          - Plex helper await_count == 1
        After second run:
          - mirror count STILL == SUGGESTIONS_TARGET_SIZE (no further mutation)
          - Plex helper await_count STILL == 1 (gate short-circuits)
        """
        from app.services import suggestions_service
        from app.services.suggestions_service import (
            SUGGESTIONS_TARGET_SIZE,
            _count_mirror_rows_sync,
            run_phase_08_3_trim_suggestions_mirror_to_target,
        )

        self._seed_mirror_rows(db_phase7, SUGGESTIONS_TARGET_SIZE + 5)
        _seed_managed_suggestions(db_phase7, plex_rating_key="999")
        _seed_plex_creds(db_phase7)

        plex_mock = AsyncMock(return_value=SUGGESTIONS_TARGET_SIZE)
        monkeypatch.setattr(
            suggestions_service,
            "remove_tracks_from_suggestions_playlist",
            plex_mock,
        )

        # First run — trims.
        _run_async(run_phase_08_3_trim_suggestions_mirror_to_target())
        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE
        assert plex_mock.await_count == 1, (
            f"First run must call Plex helper once; got {plex_mock.await_count}"
        )

        # Second run — gate must short-circuit.
        _run_async(run_phase_08_3_trim_suggestions_mirror_to_target())
        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE, (
            f"Second run must NOT mutate mirror; got {_count_mirror_rows_sync()}"
        )
        assert plex_mock.await_count == 1, (
            f"Second run must NOT call Plex helper; await_count={plex_mock.await_count}"
        )

    def test_phase_08_3_trim_handles_plex_notfound(
        self, db_phase7, monkeypatch,
    ):
        """Pre-seed SUGGESTIONS_TARGET_SIZE + 5 rows. Monkeypatch remove helper with
        side_effect=plexapi.exceptions.NotFound. Expect:
          - no exception bubbles out of the migration
          - mirror count == SUGGESTIONS_TARGET_SIZE (DB trim committed even though Plex push raised)
          - MigrationLog stamped with completed_at not None
            (Plex failure does NOT block the success stamp)
        """
        from plexapi import exceptions as _plexex

        from app.models.vibe import MigrationLog
        from app.services import suggestions_service
        from app.services.suggestions_service import (
            PHASE_08_3_MIGRATION_ID,
            SUGGESTIONS_TARGET_SIZE,
            _count_mirror_rows_sync,
            run_phase_08_3_trim_suggestions_mirror_to_target,
        )

        self._seed_mirror_rows(db_phase7, SUGGESTIONS_TARGET_SIZE + 5)
        _seed_managed_suggestions(db_phase7, plex_rating_key="999")
        _seed_plex_creds(db_phase7)

        plex_mock = AsyncMock(
            side_effect=_plexex.NotFound("(404) not_found"),
        )
        monkeypatch.setattr(
            suggestions_service,
            "remove_tracks_from_suggestions_playlist",
            plex_mock,
        )

        # Must not raise.
        _run_async(run_phase_08_3_trim_suggestions_mirror_to_target())

        # DB trim committed despite Plex failure.
        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE, (
            f"DB trim must commit even when Plex NotFound; got {_count_mirror_rows_sync()}"
        )

        # Stamp fires — the DB trim was the loop-unstall win.
        db_phase7.expire_all()
        log = db_phase7.exec(
            select(MigrationLog).where(
                MigrationLog.phase_id == PHASE_08_3_MIGRATION_ID
            )
        ).first()
        assert log is not None and log.completed_at is not None, (
            "Plex NotFound must NOT block the success stamp — the DB trim "
            "was the actual loop-unstall win"
        )


# ---------------------------------------------------------------------------
# 260517-nkt Task 2 — `remove_tracks_from_suggestions_playlist` unit tests.
#
# Async helper: removes a set of rating keys from the Composer · Suggestions
# Plex playlist. Pre-flight guards on ``is_managed_playlist`` (OPS-06 /
# Pitfall 20). All PlexAPI work routes through ``asyncio.to_thread``
# (Phase 5 Convention #1). NotFound is intentionally NOT caught — the
# caller (discovery_call_weekly in Task 3) owns the self-heal path.
# ---------------------------------------------------------------------------


class TestRemoveTracksFromSuggestionsPlaylist:
    """260517-nkt Task 2 — async Plex remove helper tests.

    Monkeypatches ``PlexServer`` at the suggestions_service module layer
    (lazy import: the helper does ``from plexapi.server import PlexServer``
    inside the function body, so the test stubs ``plexapi.server.PlexServer``
    on sys.modules instead).
    """

    def test_remove_tracks_empty_list_returns_zero_no_plex_call(
        self, db_phase7, monkeypatch,
    ):
        """Empty input → return 0 immediately; PlexServer never constructed.

        Spy: replace ``plexapi.server.PlexServer`` with a sentinel that
        raises if called. The helper's empty-list guard must fire BEFORE
        any import/construction.
        """
        import plexapi.server as _plexsvr
        from app.services.suggestions_service import (
            remove_tracks_from_suggestions_playlist,
        )

        def _boom(*a, **kw):
            raise RuntimeError("PlexServer must not be constructed")

        monkeypatch.setattr(_plexsvr, "PlexServer", _boom)

        result = _run_async(
            remove_tracks_from_suggestions_playlist(
                "http://localhost:32400", "tok", "12345", [],
            )
        )
        assert result == 0

    def test_remove_tracks_raises_permission_error_when_not_managed(
        self, db_phase7, monkeypatch,
    ):
        """is_managed_playlist → False ⇒ PermissionError; PlexServer
        never constructed (guard fires before any Plex call).
        """
        import plexapi.server as _plexsvr
        from app.services import plex_playlist_service
        from app.services.suggestions_service import (
            remove_tracks_from_suggestions_playlist,
        )

        def _boom(*a, **kw):
            raise RuntimeError("PlexServer must not be constructed")

        monkeypatch.setattr(_plexsvr, "PlexServer", _boom)
        monkeypatch.setattr(
            plex_playlist_service, "is_managed_playlist",
            lambda rk: False,
        )

        with pytest.raises(PermissionError) as exc_info:
            _run_async(
                remove_tracks_from_suggestions_playlist(
                    "http://localhost:32400", "tok", "99999",
                    ["rk-1", "rk-2"],
                )
            )
        # Sanity: OPS-06 / Pitfall 20 message is preserved.
        msg = str(exc_info.value)
        assert "OPS-06" in msg or "Pitfall 20" in msg
        assert "99999" in msg

    def test_remove_tracks_calls_removeItems_via_to_thread(
        self, db_phase7, monkeypatch,
    ):
        """is_managed_playlist → True ⇒ removeItems called once with the
        list of fetched items; helper returns the post-removal playlist
        item count.
        """
        import plexapi.server as _plexsvr
        from unittest.mock import MagicMock
        from app.services import plex_playlist_service
        from app.services.suggestions_service import (
            remove_tracks_from_suggestions_playlist,
        )

        monkeypatch.setattr(
            plex_playlist_service, "is_managed_playlist",
            lambda rk: True,
        )

        # 261128-ee3: removal matches the PLAYLIST'S OWN items by ratingKey
        # — no per-track library fetchItem (a 404 on a vanished library
        # track used to abort the whole removal). The stub server raises
        # for any non-playlist key to prove no track lookup happens.
        def _item(rk):
            m = MagicMock(name=f"item-{rk}")
            m.ratingKey = rk
            return m

        on_playlist = [_item(k) for k in (10, 11, 12, 20, 21)]
        state = {"items": list(on_playlist)}
        removeItems_calls: list = []

        def _remove(items):
            removeItems_calls.append(list(items))
            drop = {i.ratingKey for i in items}
            state["items"] = [i for i in state["items"] if i.ratingKey not in drop]

        playlist_stub = MagicMock(name="playlist")
        playlist_stub.items.side_effect = lambda: list(state["items"])
        playlist_stub.removeItems.side_effect = _remove

        class _StubPlexServer:
            def __init__(self, url, token, timeout=None):
                pass

            def fetchItem(self, key):
                if key == 12345:
                    return playlist_stub
                raise AssertionError(f"unexpected library lookup: {key!r}")

        monkeypatch.setattr(_plexsvr, "PlexServer", _StubPlexServer)

        # "99" is not on the playlist (already gone) — must be tolerated.
        result = _run_async(
            remove_tracks_from_suggestions_playlist(
                "http://localhost:32400", "tok", "12345",
                ["10", "11", "12", "99"],
            )
        )
        assert result == 2
        assert len(removeItems_calls) == 1
        assert [i.ratingKey for i in removeItems_calls[0]] == [10, 11, 12]

    def test_remove_falls_back_per_item_when_batch_fails(self):
        """261128-ee3 — one item Plex refuses must not block the others."""
        from unittest.mock import MagicMock
        from app.services.plex_playlist_service import (
            remove_rating_keys_from_playlist_sync,
        )

        items = []
        for rk in (1, 2, 3):
            m = MagicMock(name=f"item-{rk}")
            m.ratingKey = rk
            items.append(m)
        removed: list = []

        def _remove(batch):
            if len(batch) > 1:
                raise RuntimeError("batch rejected")
            if batch[0].ratingKey == 2:
                raise RuntimeError("bad item")
            removed.append(batch[0].ratingKey)

        playlist = MagicMock()
        playlist.items.return_value = items
        playlist.removeItems.side_effect = _remove

        missing = remove_rating_keys_from_playlist_sync(playlist, ["1", "2", "3"])
        assert removed == [1, 3]
        assert missing == []


class TestUnratedSqlRefill:
    """Hotfix 260516 — SQL refill must surface UNRATED tracks only.

    The Phase 7.1 SUGG-12 SQL refill originally read from ``TrackVibe.distance``,
    which only contains rated tracks (``vibe_service._slot_track_inner`` skips
    ``user_rating in (None, 0, 0.0)``). Result: Suggestions filled with 5-star
    library tracks instead of unrated/unlistened content.

    These tests pin the corrected behavior: tracks with ``user_rating > 0``
    must be excluded; tracks with ``user_rating IS NULL`` or ``= 0`` must be
    eligible. Ordering still follows distance-to-centroid (z-score space).
    """

    def _seed_track_unrated(
        self, session, *, rk: str, energy: float = 0.5, tempo: float = 120.0,
        danceability: float = 0.5, valence: float = 0.5,
        user_rating=None, artist: str = "ArtistU",
    ):
        from app.models.track import Track
        t = Track(
            plex_rating_key=rk, title=f"Title {rk}", artist=artist,
            energy=energy, tempo=tempo,
            danceability=danceability, valence=valence,
            user_rating=user_rating,
        )
        session.add(t)
        session.commit()
        session.refresh(t)
        return t

    def test_rated_track_excluded_from_helper(self, db_phase7):
        """Rated track (user_rating > 0) MUST NOT appear in the helper result."""
        from app.services.suggestions_service import (
            _read_top_n_unrated_for_vibe_sync,
        )

        v = _seed_vibe(db_phase7, "active")
        self._seed_track_unrated(db_phase7, rk="rated-1", user_rating=10.0)
        self._seed_track_unrated(db_phase7, rk="rated-2", user_rating=5.0)
        unrated_a = self._seed_track_unrated(db_phase7, rk="unrated-a")
        unrated_b = self._seed_track_unrated(db_phase7, rk="unrated-b", user_rating=0.0)

        rows = _read_top_n_unrated_for_vibe_sync(v.id)
        picked = {r["track_id"] for r in rows}
        assert unrated_a.id in picked
        assert unrated_b.id in picked
        # Both rated rows are absent.
        rated_ids = {
            t.id for t in db_phase7.exec(select(__import__("app.models.track", fromlist=["Track"]).Track)).all()
            if t.user_rating and t.user_rating > 0
        }
        assert rated_ids.isdisjoint(picked)

    def test_refill_mirror_sql_does_not_surface_rated_tracks(self, db_phase7):
        """End-to-end: refill_mirror_sql with a mix of rated + unrated tracks
        MUST only insert unrated rows into the mirror."""
        from app.services import suggestions_service
        from app.models.suggestions import SuggestionsMirror

        _seed_managed_suggestions(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        rated_ids = []
        unrated_ids = []
        for i in range(5):
            t = self._seed_track_unrated(
                db_phase7, rk=f"rated-{i}", user_rating=10.0,
            )
            rated_ids.append(t.id)
            # Seed TrackVibe so library-share weight resolves > 0
            # (mimics post-clustering state for rated tracks).
            from app.models.vibe import TrackVibe
            db_phase7.add(TrackVibe(
                track_id=t.id, vibe_id=v.id, distance=0.1,
                assigned_at=datetime.now(timezone.utc).isoformat(),
                assigned_by="cluster",
            ))
        for i in range(5):
            t = self._seed_track_unrated(db_phase7, rk=f"unrated-{i}")
            unrated_ids.append(t.id)
        db_phase7.commit()

        _run_async(suggestions_service.refill_mirror_sql(target=5))

        mirror_track_ids = {
            r.track_id for r in db_phase7.exec(select(SuggestionsMirror)).all()
        }
        # Mirror must contain ONLY unrated tracks.
        assert mirror_track_ids.issubset(set(unrated_ids))
        assert set(rated_ids).isdisjoint(mirror_track_ids)

    def test_ordering_by_centroid_distance(self, db_phase7):
        """Tracks closer to the vibe centroid (in z-score space) come first.

        Uses two vibes so std > 0 across centroids and z-score math is
        non-degenerate. Then seeds unrated tracks at varying distances and
        asserts the helper returns them in ASC distance order.
        """
        from app.services.suggestions_service import (
            _read_top_n_unrated_for_vibe_sync,
        )
        # Two vibes give us non-degenerate mean/std across the centroid set.
        v_lo = _seed_vibe(db_phase7, "low_energy")
        v_hi = _seed_vibe(db_phase7, "high_energy")
        # Override the v_hi centroid to be distinct from v_lo's default 0.5.
        v_hi.centroid_energy = 0.9
        v_hi.centroid_valence = 0.9
        db_phase7.add(v_hi)
        db_phase7.commit()

        # Three unrated tracks with varying proximity to v_lo's centroid
        # (0.5, 120, 0.5, 0.5).
        far = self._seed_track_unrated(
            db_phase7, rk="far", energy=0.9, valence=0.9,
        )
        mid = self._seed_track_unrated(
            db_phase7, rk="mid", energy=0.7, valence=0.7,
        )
        near = self._seed_track_unrated(
            db_phase7, rk="near", energy=0.5, valence=0.5,
        )

        rows = _read_top_n_unrated_for_vibe_sync(v_lo.id)
        # All three should be present.
        order = [r["track_id"] for r in rows]
        assert near.id in order
        assert mid.id in order
        assert far.id in order
        # And ordered: near < mid < far.
        assert order.index(near.id) < order.index(mid.id) < order.index(far.id)

    def test_excludes_tracks_missing_audio_features(self, db_phase7):
        """Tracks with NULL energy/tempo/danceability/valence are excluded
        (cannot compute distance)."""
        from app.services.suggestions_service import (
            _read_top_n_unrated_for_vibe_sync,
        )
        from app.models.track import Track

        v = _seed_vibe(db_phase7, "active")
        # Unrated track with NO audio features yet.
        t_no_feat = Track(
            plex_rating_key="no-feat", title="No Features", artist="A",
            energy=None, tempo=None, danceability=None, valence=None,
        )
        db_phase7.add(t_no_feat)
        # Unrated track WITH features.
        t_ok = self._seed_track_unrated(db_phase7, rk="ok")
        db_phase7.commit()

        rows = _read_top_n_unrated_for_vibe_sync(v.id)
        picked = {r["track_id"] for r in rows}
        assert t_ok.id in picked
        assert t_no_feat.id not in picked

    def test_excludes_tracks_in_suggestionsmirror(self, db_phase7):
        """Existing mirror members are not re-surfaced (dedupe)."""
        from app.services.suggestions_service import (
            _read_top_n_unrated_for_vibe_sync,
        )
        from app.models.suggestions import SuggestionsMirror

        v = _seed_vibe(db_phase7, "active")
        t_in_mirror = self._seed_track_unrated(db_phase7, rk="in-mirror")
        t_eligible = self._seed_track_unrated(db_phase7, rk="eligible")
        db_phase7.add(SuggestionsMirror(
            track_id=t_in_mirror.id, position=0,
            added_at=datetime.now(timezone.utc).isoformat(),
        ))
        db_phase7.commit()

        rows = _read_top_n_unrated_for_vibe_sync(v.id)
        picked = {r["track_id"] for r in rows}
        assert t_in_mirror.id not in picked
        assert t_eligible.id in picked

    def test_inactive_vibe_returns_empty(self, db_phase7):
        """Archived vibes never surface picks (mirrors rated-helper behavior)."""
        from app.services.suggestions_service import (
            _read_top_n_unrated_for_vibe_sync,
        )

        v = _seed_vibe(db_phase7, "archived", is_active=False)
        self._seed_track_unrated(db_phase7, rk="u1")
        self._seed_track_unrated(db_phase7, rk="u2")

        rows = _read_top_n_unrated_for_vibe_sync(v.id)
        assert rows == []


class TestNoLegacyLlmRefillRefs:
    """Phase 7.1 D-D1 — guarantee the Phase 7 LLM ranking refill path
    cannot return.

    These four tests are belt-and-suspenders against:

    - someone re-adds the deleted whole-queue or per-vibe LLM refill
      function thinking they're "improving" suggestions
    - someone resurrects the hotfix-260514-e6w max_tokens constant
      (now replaced by DISCOVERY_MAX_TOKENS_FLOOR in
      suggestions_discovery.py) to silence a test failure
    - someone adds a new Anthropic call in suggestions_service
      instead of the suggestions_discovery module

    AST (not grep) so docstrings, comments, and historical SUMMARY
    references do not trip the assertions.
    """

    def _module_path(self) -> Path:
        return (
            Path(__file__).parent.parent
            / "app"
            / "services"
            / "suggestions_service.py"
        )

    def _walk(self):
        source = self._module_path().read_text()
        return ast.parse(source)

    def test_no_refill_suggestions_queue_reference_in_suggestions_service(
        self,
    ):
        """No def, no Call, no Attribute access referencing
        refill_suggestions_queue."""
        tree = self._walk()
        violations: list = []
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and node.name == "refill_suggestions_queue":
                violations.append(
                    f"def refill_suggestions_queue at line "
                    f"{node.lineno}"
                )
            if isinstance(node, ast.Call) and isinstance(
                node.func, ast.Name
            ):
                if node.func.id == "refill_suggestions_queue":
                    violations.append(
                        f"call refill_suggestions_queue() at line "
                        f"{node.lineno}"
                    )
            if isinstance(node, ast.Attribute):
                if node.attr == "refill_suggestions_queue":
                    violations.append(
                        f".refill_suggestions_queue access at line "
                        f"{node.lineno}"
                    )

        assert violations == [], (
            "Phase 7.1 D-D1 violation: refill_suggestions_queue must "
            "stay deleted from app/services/suggestions_service.py:\n"
            + "\n".join(violations)
        )

    def test_no_refill_suggestions_for_vibe_reference_in_suggestions_service(
        self,
    ):
        """No def, no Call referencing refill_suggestions_for_vibe."""
        tree = self._walk()
        violations: list = []
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and node.name == "refill_suggestions_for_vibe":
                violations.append(
                    f"def refill_suggestions_for_vibe at line "
                    f"{node.lineno}"
                )
            if isinstance(node, ast.Call) and isinstance(
                node.func, ast.Name
            ):
                if node.func.id == "refill_suggestions_for_vibe":
                    violations.append(
                        f"call refill_suggestions_for_vibe() at line "
                        f"{node.lineno}"
                    )

        assert violations == [], (
            "Phase 7.1 D-D1 violation: refill_suggestions_for_vibe "
            "must stay deleted from app/services/suggestions_service.py:\n"
            + "\n".join(violations)
        )

    def test_no_suggestions_rank_max_tokens_constant_in_suggestions_service(
        self,
    ):
        """No assignment, no reference to SUGGESTIONS_RANK_MAX_TOKENS."""
        tree = self._walk()
        violations: list = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and target.id == "SUGGESTIONS_RANK_MAX_TOKENS"
                    ):
                        violations.append(
                            f"SUGGESTIONS_RANK_MAX_TOKENS assignment "
                            f"at line {node.lineno}"
                        )
            if (
                isinstance(node, ast.Name)
                and node.id == "SUGGESTIONS_RANK_MAX_TOKENS"
            ):
                violations.append(
                    f"SUGGESTIONS_RANK_MAX_TOKENS reference at line "
                    f"{node.lineno}"
                )

        assert violations == [], (
            "Phase 7.1 D-D1 violation: SUGGESTIONS_RANK_MAX_TOKENS "
            "constant must stay deleted (introduced by quick task "
            "260514-e6w; replaced by DISCOVERY_MAX_TOKENS_FLOOR in "
            "suggestions_discovery.py):\n"
            + "\n".join(violations)
        )

    def test_no_anthropic_call_in_suggestions_service(self):
        """Phase 7.1 architectural invariant: Anthropic calls live ONLY
        in app/services/suggestions_discovery.py. The SQL hot path in
        suggestions_service.py is free; if a call_with_structured_output
        invocation reappears here, the per-event LLM cost regression
        from quick task 260514-e6w is back.
        """
        tree = self._walk()
        violations: list = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            attr_match = (
                isinstance(func, ast.Attribute)
                and func.attr == "call_with_structured_output"
            )
            name_match = (
                isinstance(func, ast.Name)
                and func.id == "call_with_structured_output"
            )
            if attr_match or name_match:
                violations.append(
                    f"call_with_structured_output(...) at line "
                    f"{node.lineno}"
                )

        assert violations == [], (
            "Phase 7.1 D-D1 violation: Anthropic call_with_structured_"
            "output found in app/services/suggestions_service.py — "
            "Option C architecture forbids per-event LLM calls in this "
            "module:\n"
            + "\n".join(violations)
        )


class TestRefillFallbackToRated:
    """Hotfix 260517-vyq originally fell back to the rated TrackVibe pool when
    a vibe's unrated pool was empty. Phase 10 (SUGG-15 / D-08) removed that
    fallback: rated songs never enter the Suggestions queue (resurfacing
    rated favorites is Phase 11's rediscovery share).
    """

    def test_rated_only_library_yields_zero_picks(self, db_phase7):
        """Seed only rated tracks (no unrated) → refill makes zero picks and
        the mirror stays empty (SUGG-15)."""
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track
        from app.models.vibe import TrackVibe
        from app.services import suggestions_service

        _seed_managed_suggestions(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        # 3 rated tracks WITH features + TrackVibe rows. No unrated tracks.
        rated_ids = []
        for i in range(3):
            t = Track(
                plex_rating_key=f"rated-{i}", title=f"T{i}", artist="A",
                energy=0.5, tempo=120.0, danceability=0.5, valence=0.5,
                user_rating=10.0,
            )
            db_phase7.add(t)
            db_phase7.commit()
            db_phase7.refresh(t)
            rated_ids.append(t.id)
            db_phase7.add(TrackVibe(
                track_id=t.id, vibe_id=v.id, distance=0.1,
                assigned_at=datetime.now(timezone.utc).isoformat(),
                assigned_by="cluster",
            ))
        db_phase7.commit()

        result = _run_async(suggestions_service.refill_mirror_sql(target=3))

        assert result.picks_made == 0
        mirror_rows = db_phase7.exec(select(SuggestionsMirror)).all()
        assert mirror_rows == [], (
            "Rated songs must never be queued (SUGG-15); "
            f"got track_ids {[r.track_id for r in mirror_rows]} "
            f"(rated ids {rated_ids})"
        )

    def test_prefers_unrated_when_both_available(self, db_phase7):
        """Mixed unrated + rated → unrated takes precedence (no fallback fires)."""
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track
        from app.models.vibe import TrackVibe
        from app.services import suggestions_service

        _seed_managed_suggestions(db_phase7)
        v = _seed_vibe(db_phase7, "active")
        # 3 rated WITH TrackVibe rows.
        rated_ids = []
        for i in range(3):
            t = Track(
                plex_rating_key=f"rated-{i}", title=f"R{i}", artist="A",
                energy=0.5, tempo=120.0, danceability=0.5, valence=0.5,
                user_rating=10.0,
            )
            db_phase7.add(t)
            db_phase7.commit()
            db_phase7.refresh(t)
            rated_ids.append(t.id)
            db_phase7.add(TrackVibe(
                track_id=t.id, vibe_id=v.id, distance=0.1,
                assigned_at=datetime.now(timezone.utc).isoformat(),
                assigned_by="cluster",
            ))
        # 3 unrated WITH features (so they pass the helper's NOT NULL check).
        unrated_ids = []
        for i in range(3):
            t = Track(
                plex_rating_key=f"unrated-{i}", title=f"U{i}", artist="B",
                energy=0.5, tempo=120.0, danceability=0.5, valence=0.5,
                user_rating=None,
            )
            db_phase7.add(t)
            db_phase7.commit()
            db_phase7.refresh(t)
            unrated_ids.append(t.id)
        db_phase7.commit()

        _run_async(suggestions_service.refill_mirror_sql(target=3))

        mirror_rows = db_phase7.exec(select(SuggestionsMirror)).all()
        picked_ids = {r.track_id for r in mirror_rows}
        # Mirror must be ALL unrated; rated pool is not touched when
        # unrated is available.
        assert picked_ids.issubset(set(unrated_ids))
        assert picked_ids.isdisjoint(set(rated_ids))


# ---------------------------------------------------------------------------
# 261128-ee3 — suggestions freshness: diversity selection + weekly expiry.
# ---------------------------------------------------------------------------


class TestSelectDiversePicks:
    @staticmethod
    def _pool(spec):
        """spec: list of artist names in distance order."""
        return [
            {"track_id": i, "artist": a, "distance": i * 0.01}
            for i, a in enumerate(spec)
        ]

    def test_caps_tracks_per_artist(self):
        import random
        from app.services.suggestions_service import select_diverse_picks

        pool = self._pool(["A"] * 10 + ["B"] * 10 + ["C"] * 10)
        picks = select_diverse_picks(
            pool, 6, {}, set(), rng=random.Random(1),
        )
        artists = [p["artist"] for p in picks]
        assert len(picks) == 6
        assert all(artists.count(a) == 2 for a in "ABC")

    def test_existing_queue_counts_toward_cap(self):
        import random
        from app.services.suggestions_service import select_diverse_picks

        pool = self._pool(["A"] * 5 + ["B"] * 5)
        counts = {"a": 2}  # queue already holds 2 by artist A
        picks = select_diverse_picks(
            pool, 2, counts, set(), rng=random.Random(2),
        )
        assert [p["artist"] for p in picks] == ["B", "B"]

    def test_cooldown_artists_deprioritized(self):
        import random
        from app.services.suggestions_service import select_diverse_picks

        pool = self._pool(["A"] * 5 + ["B"] * 5)
        picks = select_diverse_picks(
            pool, 2, {}, {"a"}, rng=random.Random(3),
        )
        assert {p["artist"] for p in picks} == {"B"}

    def test_relaxes_to_fill_single_artist_pool(self):
        import random
        from app.services.suggestions_service import select_diverse_picks

        pool = self._pool(["Solo"] * 8)
        picks = select_diverse_picks(
            pool, 5, {}, {"solo"}, rng=random.Random(4),
        )
        assert len(picks) == 5
        assert len({p["track_id"] for p in picks}) == 5

    def test_reaches_beyond_the_closest_matches(self):
        """Weighted, not top-k: across many draws the tail gets picked."""
        import random
        from app.services.suggestions_service import select_diverse_picks

        pool = self._pool([f"X{i}" for i in range(400)])
        rng = random.Random(5)
        seen = set()
        for _ in range(50):
            seen.update(
                p["track_id"]
                for p in select_diverse_picks(pool, 5, {}, set(), rng=rng)
            )
        assert max(seen) >= 100


class TestExpireAndRefresh:
    def test_expires_only_stale_rows_and_refills(self, db_phase7, monkeypatch):
        from datetime import timedelta
        from unittest.mock import AsyncMock
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track
        from app.services import suggestions_service

        now = datetime.now(timezone.utc)
        for i, age in enumerate((20, 15, 3)):
            t = Track(plex_rating_key=f"rk-{i}", title=f"T{i}", artist="A")
            db_phase7.add(t)
            db_phase7.commit()
            db_phase7.refresh(t)
            db_phase7.add(SuggestionsMirror(
                track_id=t.id, position=i,
                added_at=(now - timedelta(days=age)).isoformat(),
            ))
        db_phase7.commit()

        refill = AsyncMock(return_value=suggestions_service.RefillResult(
            picks_made=2, shortlist_size=0, latency_ms=0,
            cost_usd=0.0, breaker_tripped=False,
        ))
        monkeypatch.setattr(suggestions_service, "refill_mirror_sql", refill)

        expired, refilled = _run_async(
            suggestions_service.expire_and_refresh_suggestions(14)
        )
        assert (expired, refilled) == (2, 2)
        refill.assert_awaited_once()
        db_phase7.expire_all()
        remaining = db_phase7.exec(select(SuggestionsMirror)).all()
        assert len(remaining) == 1


# ---------------------------------------------------------------------------
# 261128-ee3 — never create duplicate "Composer · Suggestions" playlists;
# weekly cleanup of existing duplicates.
# ---------------------------------------------------------------------------


class _DupFakeTrack:
    def __init__(self, rk):
        self.ratingKey = rk


class _DupFakePlaylist:
    def __init__(self, rk, title, items=()):
        self.ratingKey = rk
        self.title = title
        self._items = list(items)
        self.deleted = False

    def items(self):
        return list(self._items)

    def addItems(self, items):
        self._items.extend(items)

    def delete(self):
        self.deleted = True


def _make_dup_server(playlists, *, fetch_error=None):
    from plexapi.exceptions import NotFound

    created: list = []

    class _Server:
        def __init__(self, url, token, timeout=None):
            pass

        def fetchItem(self, key):
            if fetch_error is not None:
                raise fetch_error
            for pl in playlists:
                if str(pl.ratingKey) == str(key):
                    return pl
            raise NotFound(f"{key} not found")

        def fetchItems(self, path):
            keys = path.rstrip("/").split("/")[-1].split(",")
            return [_DupFakeTrack(k) for k in keys]

        def playlists(self):
            return list(playlists)

        def createPlaylist(self, title, items):
            pl = _DupFakePlaylist("new-rk", title, items)
            created.append(pl)
            playlists.append(pl)
            return pl

    return _Server, created


class TestNoDuplicateSuggestionsPlaylist:
    def _run(self, db_phase7, monkeypatch, playlists, registered_rk,
             fetch_error=None):
        import plexapi.server as _plexsvr
        from app.services import suggestions_service

        _seed_managed_suggestions(db_phase7, plex_rating_key=registered_rk)
        server, created = _make_dup_server(
            playlists, fetch_error=fetch_error,
        )
        monkeypatch.setattr(_plexsvr, "PlexServer", server)
        rk = _run_async(
            suggestions_service._materialize_suggestions_plex_playlist(
                "http://plex", "tok", ["1", "2"],
            )
        )
        return rk, created

    def test_reuses_registered_playlist_when_it_still_exists(
        self, db_phase7, monkeypatch,
    ):
        """A stale-TRACK 404 sent callers here while the playlist was fine."""
        live = _DupFakePlaylist("500", "Composer · Suggestions",
                                [_DupFakeTrack("1")])
        rk, created = self._run(db_phase7, monkeypatch, [live], "500")
        assert rk == "500"
        assert created == []
        assert sorted(i.ratingKey for i in live.items()) == ["1", "2"]

    def test_adopts_same_title_playlist_when_registered_is_gone(
        self, db_phase7, monkeypatch,
    ):
        orphan = _DupFakePlaylist("777", "Composer · Suggestions")
        other = _DupFakePlaylist("888", "My Mix")
        rk, created = self._run(
            db_phase7, monkeypatch, [other, orphan], "500",
        )
        assert rk == "777"
        assert created == []

    def test_creates_only_when_none_exists(self, db_phase7, monkeypatch):
        rk, created = self._run(
            db_phase7, monkeypatch,
            [_DupFakePlaylist("888", "My Mix")], "500",
        )
        assert rk == "new-rk"
        assert len(created) == 1

    def test_does_not_create_on_non_notfound_error(
        self, db_phase7, monkeypatch,
    ):
        rk, created = self._run(
            db_phase7, monkeypatch, [], "500",
            fetch_error=ConnectionError("plex unreachable"),
        )
        assert rk is None
        assert created == []


class TestDeleteDuplicateSuggestionsPlaylists:
    def test_deletes_only_unregistered_same_title_copies(self):
        import plexapi.server as _plexsvr
        from unittest.mock import patch
        from app.services.suggestions_service import (
            _delete_duplicate_suggestions_playlists_sync,
        )

        live = _DupFakePlaylist("500", "Composer · Suggestions")
        dup1 = _DupFakePlaylist("601", "Composer · Suggestions")
        dup2 = _DupFakePlaylist("602", "Composer · Suggestions")
        vibe = _DupFakePlaylist("700", "Composer · Workout")
        mine = _DupFakePlaylist("800", "Suggestions")
        server, _ = _make_dup_server([live, dup1, dup2, vibe, mine])
        with patch.object(_plexsvr, "PlexServer", server):
            deleted = _delete_duplicate_suggestions_playlists_sync(
                "http://plex", "tok", "500",
            )
        assert sorted(deleted) == ["601", "602"]
        assert dup1.deleted and dup2.deleted
        assert not (live.deleted or vibe.deleted or mine.deleted)

    def test_deletes_nothing_if_registered_playlist_missing(self):
        import pytest
        import plexapi.server as _plexsvr
        from unittest.mock import patch
        from plexapi.exceptions import NotFound
        from app.services.suggestions_service import (
            _delete_duplicate_suggestions_playlists_sync,
        )

        dup = _DupFakePlaylist("601", "Composer · Suggestions")
        server, _ = _make_dup_server([dup])
        with patch.object(_plexsvr, "PlexServer", server):
            with pytest.raises(NotFound):
                _delete_duplicate_suggestions_playlists_sync(
                    "http://plex", "tok", "500",
                )
        assert not dup.deleted
