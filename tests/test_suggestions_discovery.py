"""Phase 7.1 Plan 01 — DiscoveryState model + LLMUsage.error_text +
REQUIREMENTS.md regression tests + conftest fixture smoke test.

Plan 02 will append the discovery-eligible / adaptive-pick / cron
registration test classes; Plan 03 will append the AST regression for
no `max_tokens=2000` literals.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.database import get_engine, init_db
from app.models.llm_usage import LLMUsage
from app.models.vibe import DiscoveryState


class TestDiscoveryStateModel:
    def test_discovery_state_created_with_defaults(self, fresh_db):
        """Fresh DB: table exists, no row seeded automatically."""
        rows = fresh_db.exec(select(DiscoveryState)).all()
        assert rows == []

        row = DiscoveryState()
        fresh_db.add(row)
        fresh_db.commit()
        fresh_db.refresh(row)
        assert row.id == 1
        assert row.plays_since_last_discovery == 0
        assert row.last_discovery_run_at is None

    def test_discovery_state_id_pk_default_one(self, fresh_db):
        """Single-row invariant — second insert at id=1 raises IntegrityError."""
        fresh_db.add(DiscoveryState())
        fresh_db.commit()

        fresh_db.add(DiscoveryState(id=1, plays_since_last_discovery=99))
        with pytest.raises(IntegrityError):
            fresh_db.commit()
        fresh_db.rollback()

    def test_discovery_state_upsert_via_read_modify(self, fresh_db):
        """Mirrors SetupState upsert: read id=1 -> mutate -> commit."""
        fresh_db.add(DiscoveryState())
        fresh_db.commit()

        row = fresh_db.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row is not None
        row.plays_since_last_discovery = 7
        row.last_discovery_run_at = "2026-05-15T03:00:00+00:00"
        fresh_db.add(row)
        fresh_db.commit()

        reread = fresh_db.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert reread.plays_since_last_discovery == 7
        assert reread.last_discovery_run_at == "2026-05-15T03:00:00+00:00"


class TestLLMUsageErrorText:
    """Phase 7.1 — additive nullable error_text column on LLMUsage."""

    def test_error_text_column_exists_after_init_db(self, fresh_db):
        from sqlalchemy import text

        with get_engine().connect() as conn:
            cols = conn.execute(text("PRAGMA table_info(llmusage)")).all()
        col_names = {row[1] for row in cols}
        assert "error_text" in col_names, (
            "Phase 7.1 _migrate_add_columns did not add LLMUsage.error_text"
        )

    def test_error_text_persists_when_set(self, fresh_db):
        row = LLMUsage(
            called_at="2026-05-15T03:00:00+00:00",
            purpose="discovery_weekly_error",
            model="claude-sonnet-4-6",
            input_tokens=0,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
            output_tokens=0,
            cost_estimate_usd=0.0,
            error_text="boom",
        )
        fresh_db.add(row)
        fresh_db.commit()
        fresh_db.refresh(row)
        assert row.error_text == "boom"

    def test_error_text_defaults_to_null(self, fresh_db):
        """Backwards-compat: existing call sites that don't pass
        error_text must still work."""
        row = LLMUsage(
            called_at="2026-05-15T03:00:00+00:00",
            purpose="taste_profile_summary",
            model="claude-sonnet-4-6",
            input_tokens=100,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
            output_tokens=50,
            cost_estimate_usd=0.001,
        )
        fresh_db.add(row)
        fresh_db.commit()
        fresh_db.refresh(row)
        assert row.error_text is None

    def test_migration_idempotent(self, fresh_db):
        """Running init_db() twice must not re-add the column or raise."""
        from sqlalchemy import text

        # Already ran once via fresh_db fixture; run again.
        init_db()
        with get_engine().connect() as conn:
            cols = conn.execute(text("PRAGMA table_info(llmusage)")).all()
        col_names = [row[1] for row in cols]
        assert col_names.count("error_text") == 1, (
            "_migrate_add_columns is not idempotent for LLMUsage.error_text"
        )


class TestConftestFixtureWiring:
    """W13 — verify db_with_phase7 was correctly promoted to conftest.py
    (importable from this NEW test file without local definition).
    """

    def test_db_with_phase7_yields_session_with_phase7_tables(
        self, db_with_phase7,
    ):
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track

        t = Track(plex_rating_key="conftest-smoke", title="t", artist="a")
        db_with_phase7.add(t)
        db_with_phase7.commit()
        db_with_phase7.refresh(t)
        assert t.id is not None

        mp = SuggestionsMirror(
            track_id=t.id,
            position=0,
            added_at="2026-05-15T03:00:00+00:00",
        )
        db_with_phase7.add(mp)
        db_with_phase7.commit()
        assert mp.id is not None


class TestRequirementsMdHasNewSuggIds:
    """Sanity check — SUGG-12, SUGG-13, SUGG-14, and SUGG-04 (REWORKED) were
    committed out-of-band in `dcfd855`. Plan 01 does NOT modify
    REQUIREMENTS.md any further; this test ensures they don't regress.
    """

    def test_sugg_12_13_14_present_and_sugg_04_marked_reworked(self):
        req_path = (
            Path(__file__).parent.parent
            / ".planning"
            / "REQUIREMENTS.md"
        )
        text = req_path.read_text()

        assert "**SUGG-12**" in text, "SUGG-12 missing from REQUIREMENTS.md"
        assert "**SUGG-13**" in text, "SUGG-13 missing from REQUIREMENTS.md"
        assert "**SUGG-14**" in text, "SUGG-14 missing from REQUIREMENTS.md"
        assert "REWORKED" in text and "7.1" in text, (
            "SUGG-04 not marked as REWORKED with 7.1 cross-link"
        )


# ---------------------------------------------------------------------------
# Task 3 — suggestions_discovery module: counter + state singleton + AST
# ---------------------------------------------------------------------------


def _run_async(coro):
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class TestIncrementPlaysSinceLastDiscovery:
    """Phase 7.1 D-A3 — counter persistence on DiscoveryState.id=1."""

    def test_increment_initializes_state_row(self, fresh_db):
        """On a fresh DB with no DiscoveryState row, calling
        ``await increment_plays_since_last_discovery()`` creates the id=1
        row with ``plays_since_last_discovery=1``.
        """
        from app.services.suggestions_discovery import (
            increment_plays_since_last_discovery,
        )

        new_count = _run_async(increment_plays_since_last_discovery())
        assert new_count == 1

        row = fresh_db.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row is not None
        assert row.plays_since_last_discovery == 1

    def test_increment_increments_existing_row(self, fresh_db):
        """With a seeded ``DiscoveryState(id=1, plays_since_last_discovery=5)``,
        the function increments to 6 and returns 6.
        """
        from app.services.suggestions_discovery import (
            increment_plays_since_last_discovery,
        )

        fresh_db.add(DiscoveryState(id=1, plays_since_last_discovery=5))
        fresh_db.commit()

        new_count = _run_async(increment_plays_since_last_discovery())
        assert new_count == 6

        # Refresh from a new query to confirm persistence.
        fresh_db.expire_all()
        row = fresh_db.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row.plays_since_last_discovery == 6


class TestDiscoveryServiceStatus:
    """Phase 5 D-08 module-singleton state pattern."""

    def test_get_state_returns_module_singleton(self, fresh_db):
        """Initial state='idle', last_increment_at=None. After a counter
        increment, last_increment_at is populated.
        """
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryServiceStatus, get_state,
            increment_plays_since_last_discovery,
        )

        # Reset the module-level singleton so this test sees a fresh state
        # regardless of earlier-test ordering (Phase 5 D-08 pattern).
        suggestions_discovery._status = DiscoveryServiceStatus()

        st_before = get_state()
        assert isinstance(st_before, DiscoveryServiceStatus)
        assert st_before.state == "idle"
        assert st_before.last_increment_at is None

        _run_async(increment_plays_since_last_discovery())

        st_after = get_state()
        assert st_after.last_increment_at is not None


class TestComputeAdaptivePickCount:
    """Phase 7.1 D-A3 — pure function mapping plays to picks. Phase 10
    D-13 scaled the range x4/3 to 4-9 for the 40-track target."""

    def test_light_listening_returns_4(self):
        from app.services.suggestions_discovery import (
            compute_adaptive_pick_count,
        )
        assert compute_adaptive_pick_count(0) == 4
        assert compute_adaptive_pick_count(10) == 4

    def test_medium_listening_returns_7(self):
        from app.services.suggestions_discovery import (
            compute_adaptive_pick_count,
        )
        assert compute_adaptive_pick_count(11) == 7
        assert compute_adaptive_pick_count(25) == 7

    def test_heavy_listening_returns_9(self):
        from app.services.suggestions_discovery import (
            compute_adaptive_pick_count,
        )
        assert compute_adaptive_pick_count(26) == 9
        assert compute_adaptive_pick_count(100) == 9


# ---------------------------------------------------------------------------
# Phase 7.1 Plan 02 Task 1 — D-A1 discovery-eligible filter + constants +
# DiscoveryPicksResponse pydantic shape. W12 boundary test included.
# ---------------------------------------------------------------------------


class TestDiscoveryEligible:
    """D-A1 + W12 — discovery candidate pool filter (90-day unplayed window,
    minus tracks already in mirror / hard negatives / 14-day SuggestionHistory).
    """

    def test_compute_discovery_eligible_returns_only_unplayed_or_old_tracks(
        self, db_with_phase7,
    ):
        """Seed 4 tracks: A (NULL), B (now), C (now-91d), D (now-30d).
        Only A and C are eligible.
        """
        from datetime import datetime, timedelta, timezone

        from app.models.track import Track
        from app.services.suggestions_discovery import (
            compute_discovery_eligible,
        )

        now = datetime.now(timezone.utc)
        db_with_phase7.add_all([
            Track(plex_rating_key="A", title="A", artist="ArtA",
                  last_viewed_at=None),
            Track(plex_rating_key="B", title="B", artist="ArtB",
                  last_viewed_at=now.isoformat()),
            Track(plex_rating_key="C", title="C", artist="ArtC",
                  last_viewed_at=(now - timedelta(days=91)).isoformat()),
            Track(plex_rating_key="D", title="D", artist="ArtD",
                  last_viewed_at=(now - timedelta(days=30)).isoformat()),
        ])
        db_with_phase7.commit()

        eligible = _run_async(compute_discovery_eligible())
        keys = {e["plex_rating_key"] for e in eligible}
        assert keys == {"A", "C"}, (
            f"Expected only A (NULL) and C (>90d), got {keys}"
        )

    def test_track_at_exactly_90_day_threshold_is_excluded(
        self, db_with_phase7,
    ):
        """W12 boundary — t.last_viewed_at < :cutoff is STRICT less-than;
        a track at the cutoff exactly is NOT included.
        Documents the ISO 8601 lexicographic ordering reliance.
        """
        from datetime import datetime, timedelta, timezone

        from app.models.track import Track
        from app.services.suggestions_discovery import (
            compute_discovery_eligible,
        )

        now = datetime.now(timezone.utc)
        cutoff_iso = (now - timedelta(days=90)).isoformat()
        db_with_phase7.add(Track(
            plex_rating_key="boundary-track",
            title="At Boundary",
            artist="Test",
            last_viewed_at=cutoff_iso,
        ))
        db_with_phase7.commit()

        # Patch datetime.now inside the helper to a fixed instant so the
        # 90-day cutoff exactly equals our seeded last_viewed_at — without
        # this freeze, the function's own now() drifts past the seeded
        # timestamp by the microseconds of test execution, and the row
        # appears eligible (false positive for the boundary case).
        from unittest.mock import patch

        from app.services import suggestions_discovery as _sd
        from datetime import datetime as _dt
        class _FrozenNow(_dt):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.astimezone(tz)
        with patch.object(_sd, "datetime", _FrozenNow):
            eligible = _run_async(compute_discovery_eligible())
        keys = {e["plex_rating_key"] for e in eligible}
        assert "boundary-track" not in keys, (
            "Track at exactly 90-day cutoff should be excluded "
            "(strict less-than boundary; W12 invariant)"
        )

    def test_compute_discovery_eligible_excludes_in_mirror(
        self, db_with_phase7,
    ):
        """A track that satisfies the 90-day rule but is currently in
        SuggestionsMirror is excluded.
        """
        from app.models.suggestions import SuggestionsMirror
        from app.models.track import Track
        from app.services.suggestions_discovery import (
            compute_discovery_eligible,
        )

        t = Track(plex_rating_key="in-mirror", title="t", artist="a",
                  last_viewed_at=None)
        db_with_phase7.add(t)
        db_with_phase7.commit()
        db_with_phase7.refresh(t)
        db_with_phase7.add(SuggestionsMirror(
            track_id=t.id, position=0, added_at="2026-05-15T00:00:00+00:00",
        ))
        db_with_phase7.commit()

        eligible = _run_async(compute_discovery_eligible())
        keys = {e["plex_rating_key"] for e in eligible}
        assert "in-mirror" not in keys

    def test_compute_discovery_eligible_excludes_hard_negative_track(
        self, db_with_phase7,
    ):
        """A track with NegativeSignal(signal_type='hard_track') is excluded."""
        from app.models.suggestions import NegativeSignal
        from app.models.track import Track
        from app.services.suggestions_discovery import (
            compute_discovery_eligible,
        )

        t = Track(plex_rating_key="hard-track", title="t", artist="a",
                  last_viewed_at=None)
        db_with_phase7.add(t)
        db_with_phase7.commit()
        db_with_phase7.refresh(t)
        db_with_phase7.add(NegativeSignal(
            track_id=t.id, signal_type="hard_track",
            created_at="2026-05-15T00:00:00+00:00",
        ))
        db_with_phase7.commit()

        eligible = _run_async(compute_discovery_eligible())
        keys = {e["plex_rating_key"] for e in eligible}
        assert "hard-track" not in keys

    def test_compute_discovery_eligible_excludes_hard_negative_artist_with_recovery_pending(
        self, db_with_phase7,
    ):
        """A track whose artist has NegativeSignal(signal_type='hard_artist',
        recovery_pending=True) is excluded.
        """
        from app.models.suggestions import NegativeSignal
        from app.models.track import Track
        from app.services.suggestions_discovery import (
            compute_discovery_eligible,
        )

        db_with_phase7.add(Track(
            plex_rating_key="hard-artist-track",
            title="t", artist="HardArtistName",
            last_viewed_at=None,
        ))
        db_with_phase7.add(NegativeSignal(
            artist="HardArtistName", signal_type="hard_artist",
            recovery_pending=True,
            created_at="2026-05-15T00:00:00+00:00",
        ))
        db_with_phase7.commit()

        eligible = _run_async(compute_discovery_eligible())
        keys = {e["plex_rating_key"] for e in eligible}
        assert "hard-artist-track" not in keys

    def test_compute_discovery_eligible_excludes_recent_suggestion_history(
        self, db_with_phase7,
    ):
        """A track surfaced in SuggestionHistory within 14 days is excluded."""
        from datetime import datetime, timedelta, timezone

        from app.models.suggestions import SuggestionHistory
        from app.models.track import Track
        from app.services.suggestions_discovery import (
            compute_discovery_eligible,
        )

        t = Track(plex_rating_key="recent-history",
                  title="t", artist="a", last_viewed_at=None)
        db_with_phase7.add(t)
        db_with_phase7.commit()
        db_with_phase7.refresh(t)
        # Surfaced 3 days ago — inside the 14-day window.
        recent_iso = (
            datetime.now(timezone.utc) - timedelta(days=3)
        ).isoformat()
        db_with_phase7.add(SuggestionHistory(
            track_id=t.id, surfaced_at=recent_iso, refill_id=1,
        ))
        db_with_phase7.commit()

        eligible = _run_async(compute_discovery_eligible())
        keys = {e["plex_rating_key"] for e in eligible}
        assert "recent-history" not in keys

    # ------------------------------------------------------------------
    # Phase 7.1 Plan 04 GAP-01 — input-side candidate cap regression tests.
    # NAS UAT 2026-05-16 surfaced a ~10.5K-track cold-start case where
    # prompt assembly blew past Claude's 200K input context (202027
    # tokens). DISCOVERY_CANDIDATE_LIMIT (= 200) is the hard SQL LIMIT
    # inside _read_discovery_eligible_sync ORDER BY oldest-unplayed-first.
    # ------------------------------------------------------------------

    def test_discovery_candidate_limit_constant_pinned(self):
        """GAP-01 — DISCOVERY_CANDIDATE_LIMIT == 200 is an int."""
        from app.services.suggestions_discovery import (
            DISCOVERY_CANDIDATE_LIMIT,
        )
        assert isinstance(DISCOVERY_CANDIDATE_LIMIT, int)
        assert DISCOVERY_CANDIDATE_LIMIT == 200

    def test_eligible_pool_capped_at_limit(self, db_with_phase7):
        """GAP-01 — 250 NULL-last_viewed_at tracks → eligible pool is
        capped at DISCOVERY_CANDIDATE_LIMIT (default 200). Passing a
        smaller limit kwarg further reduces the cap.
        """
        from app.models.track import Track
        from app.services.suggestions_discovery import (
            DISCOVERY_CANDIDATE_LIMIT,
            _read_discovery_eligible_sync,
        )

        for i in range(250):
            db_with_phase7.add(Track(
                plex_rating_key=f"limit-{i}",
                title=f"T{i}",
                artist=f"A{i}",
                last_viewed_at=None,
            ))
        db_with_phase7.commit()

        # Default limit caps at 200.
        result = _read_discovery_eligible_sync()
        assert len(result) == DISCOVERY_CANDIDATE_LIMIT == 200, (
            f"Expected len(result) == 200, got {len(result)}"
        )

        # Smaller limit kwarg respected.
        small = _read_discovery_eligible_sync(limit=50)
        assert len(small) == 50

    def test_eligible_pool_orders_nulls_first_then_oldest(
        self, db_with_phase7,
    ):
        """GAP-01 — ORDER BY puts NULL last_viewed_at rows first, then
        oldest-played-first (last_viewed_at ASC). Mirrors the D-A1
        rediscovery semantic: the rows we most want to surface are the
        ones we have NEVER played or have not played in the longest.
        """
        from datetime import datetime, timedelta, timezone

        from app.models.track import Track
        from app.services.suggestions_discovery import (
            _read_discovery_eligible_sync,
        )

        now = datetime.now(timezone.utc)
        # 2 NULL, then oldest (200d) → 120d → 95d (all > 90d so eligible).
        db_with_phase7.add_all([
            Track(plex_rating_key="null-1", title="N1", artist="A",
                  last_viewed_at=None),
            Track(plex_rating_key="null-2", title="N2", artist="A",
                  last_viewed_at=None),
            Track(plex_rating_key="d200", title="O200", artist="A",
                  last_viewed_at=(now - timedelta(days=200)).isoformat()),
            Track(plex_rating_key="d120", title="O120", artist="A",
                  last_viewed_at=(now - timedelta(days=120)).isoformat()),
            Track(plex_rating_key="d95", title="O95", artist="A",
                  last_viewed_at=(now - timedelta(days=95)).isoformat()),
        ])
        db_with_phase7.commit()

        result = _read_discovery_eligible_sync(limit=5)
        keys = [r["plex_rating_key"] for r in result]

        # First two MUST be NULL rows (in some order — keyed by t.id).
        assert set(keys[:2]) == {"null-1", "null-2"}, (
            f"Expected NULL rows first, got {keys[:2]}"
        )
        # Then 200d, 120d, 95d in that order (oldest-played first).
        assert keys[2:] == ["d200", "d120", "d95"], (
            f"Expected ['d200','d120','d95'] after NULLs, got {keys[2:]}"
        )

    def test_compute_discovery_eligible_threads_limit_kwarg(
        self, db_with_phase7, monkeypatch,
    ):
        """GAP-01 — compute_discovery_eligible(limit=N) ultimately calls
        _read_discovery_eligible_sync with limit=N. Use monkeypatch to
        capture the limit argument the async wrapper threaded through.
        """
        from app.services import suggestions_discovery as _sd

        captured: dict = {}

        def _capture(unplayed_days=90, limit=200):
            captured["unplayed_days"] = unplayed_days
            captured["limit"] = limit
            return []

        monkeypatch.setattr(
            _sd, "_read_discovery_eligible_sync", _capture,
        )
        _run_async(_sd.compute_discovery_eligible(limit=10))
        assert captured["limit"] == 10

    def test_w12_boundary_preserved_with_limit(self, db_with_phase7):
        """GAP-01 — adding the ORDER BY / LIMIT must NOT break the W12
        boundary semantic (strict less-than on the 90-day cutoff). A
        track at exactly the cutoff is still excluded.
        """
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch

        from app.models.track import Track
        from app.services import suggestions_discovery as _sd
        from app.services.suggestions_discovery import (
            compute_discovery_eligible,
        )
        from datetime import datetime as _dt

        now = datetime.now(timezone.utc)
        cutoff_iso = (now - timedelta(days=90)).isoformat()
        db_with_phase7.add(Track(
            plex_rating_key="boundary-limit",
            title="At Boundary (Limit Plan)",
            artist="Test",
            last_viewed_at=cutoff_iso,
        ))
        db_with_phase7.commit()

        class _FrozenNow(_dt):
            @classmethod
            def now(cls, tz=None):
                return now if tz is None else now.astimezone(tz)
        with patch.object(_sd, "datetime", _FrozenNow):
            eligible = _run_async(compute_discovery_eligible())
        keys = {e["plex_rating_key"] for e in eligible}
        assert "boundary-limit" not in keys, (
            "W12 boundary regression — track at exactly cutoff must "
            "remain excluded even after LIMIT/ORDER BY changes."
        )


class TestDiscoveryConstants:
    """Phase 7.1 Plan 02 — module-level constants."""

    def test_weekly_discovery_picks_range_constant(self):
        from app.services.suggestions_discovery import (
            WEEKLY_DISCOVERY_PICKS_RANGE,
        )
        assert WEEKLY_DISCOVERY_PICKS_RANGE == (4, 9)

    def test_discovery_max_tokens_floor_constant(self):
        from app.services.suggestions_discovery import (
            DISCOVERY_MAX_TOKENS_FLOOR,
        )
        assert isinstance(DISCOVERY_MAX_TOKENS_FLOOR, int)
        assert DISCOVERY_MAX_TOKENS_FLOOR >= 8000

    def test_discovery_purpose_prefix(self):
        from app.services.suggestions_discovery import DISCOVERY_PURPOSE
        assert DISCOVERY_PURPOSE == "discovery_weekly"
        assert DISCOVERY_PURPOSE.startswith("discovery_")


class TestDiscoveryPicksResponseShape:
    """Pydantic response model for the weekly LLM discovery call."""

    def test_pydantic_parses_minimal_payload(self):
        from app.services.suggestions_discovery import (
            DiscoveryPicksResponse,
        )

        response = DiscoveryPicksResponse(
            picks=[{"track_id": 1, "rationale": "test"}]
        )
        assert len(response.picks) == 1
        assert response.picks[0].track_id == 1
        assert response.picks[0].rationale == "test"

    def test_pydantic_rejects_missing_rationale(self):
        from pydantic import ValidationError

        from app.services.suggestions_discovery import (
            DiscoveryPicksResponse,
        )

        with pytest.raises(ValidationError):
            DiscoveryPicksResponse(picks=[{"track_id": 1}])

    def test_pydantic_rejects_missing_track_id(self):
        from pydantic import ValidationError

        from app.services.suggestions_discovery import (
            DiscoveryPicksResponse,
        )

        with pytest.raises(ValidationError):
            DiscoveryPicksResponse(picks=[{"rationale": "missing id"}])


# ---------------------------------------------------------------------------
# Phase 7.1 Plan 02 Task 2 — discovery_call_weekly LLM handler tests.
# 13 tests covering happy-path, no-candidates / no-taste skip, breaker-trip,
# success-counter-reset, failure-no-reset, error_text capture, hallucinated-
# ID filter, and Blocker #5 retry semantics (MaxTokensTruncationError only).
# ---------------------------------------------------------------------------


def _seed_discovery_environment(
    db,
    *,
    num_candidates: int = 5,
    plays_since_last_discovery: int = 15,
    last_discovery_run_at=None,
    seed_taste_profile: bool = True,
):
    """Helper to seed the DB for discovery_call_weekly tests.

    Returns a dict with the seeded track ids in ``track_ids`` (in seed
    order). Used by every TestDiscoveryCallWeekly test that needs a
    candidate pool.
    """
    from datetime import datetime, timedelta, timezone

    from app.models.taste_profile import TasteProfile
    from app.models.track import Track
    from app.models.vibe import DiscoveryState

    now = datetime.now(timezone.utc)
    seeded_track_ids: list = []
    for i in range(num_candidates):
        t = Track(
            plex_rating_key=f"cand-{i}",
            title=f"Candidate {i}",
            artist=f"ArtistC{i}",
            # Make it eligible: never played OR > 90d ago.
            last_viewed_at=(now - timedelta(days=120)).isoformat() if i % 2
                            else None,
        )
        db.add(t)
    db.commit()
    # Refresh to get ids.
    from app.models.track import Track as _T
    for i in range(num_candidates):
        row = db.exec(
            select(_T).where(_T.plex_rating_key == f"cand-{i}")
        ).first()
        if row is not None:
            seeded_track_ids.append(row.id)

    # Seed DiscoveryState.
    db.add(DiscoveryState(
        id=1,
        plays_since_last_discovery=plays_since_last_discovery,
        last_discovery_run_at=last_discovery_run_at,
    ))
    db.commit()

    # Seed TasteProfile with a non-empty summary_text.
    if seed_taste_profile:
        db.add(TasteProfile(
            id=1,
            rated_track_count=50,
            summary_text="The user enjoys energetic guitar-driven tracks.",
            computed_at=now.isoformat(),
        ))
        db.commit()

    return {"track_ids": seeded_track_ids}


def _make_fake_anthropic_client(call_mock):
    """Build a stub AnthropicClient class that returns an instance whose
    ``call_with_structured_output`` is the provided AsyncMock.
    """
    class _FakeClient:
        def __init__(self, *a, **kw):
            self.call_with_structured_output = call_mock

    return _FakeClient


class TestDiscoveryCallWeekly:
    """Phase 7.1 SUGG-13 — APScheduler-fired weekly LLM discovery call.

    Mocks ``AnthropicClient``, the taste-profile helper, and the cost
    breaker at the ``app.services.suggestions_discovery`` module attribute
    layer (mirrors the test_suggestions_service.py monkeypatch pattern).
    """

    def test_discovery_call_weekly_skips_when_no_eligible_candidates(
        self, db_with_phase7, monkeypatch,
    ):
        """No eligible candidates → log warning, write LLMUsage with
        purpose='discovery_weekly_skipped_no_candidates' and error_text,
        exit cleanly. Counter NOT reset, last_discovery_run_at NOT stamped.
        """
        from app.models.llm_usage import LLMUsage
        from app.models.vibe import DiscoveryState
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import discovery_call_weekly

        # Pre-seed DiscoveryState so we can verify it's NOT reset.
        db_with_phase7.add(DiscoveryState(
            id=1, plays_since_last_discovery=15,
            last_discovery_run_at=None,
        ))
        db_with_phase7.commit()

        # No tracks seeded — eligible pool is empty.
        # Mock cost breaker to pass (won't reach it though).
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        # Counter unchanged.
        db_with_phase7.expire_all()
        row = db_with_phase7.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row.plays_since_last_discovery == 15
        assert row.last_discovery_run_at is None

        # LLMUsage row for skip with error_text populated.
        usage_rows = db_with_phase7.exec(
            select(LLMUsage).where(
                LLMUsage.purpose.like("discovery_weekly_%")
            )
        ).all()
        assert len(usage_rows) >= 1
        skip_rows = [
            r for r in usage_rows if "no_candidates" in (r.purpose or "")
        ]
        assert len(skip_rows) == 1
        assert skip_rows[0].error_text == "no eligible candidates"

    def test_discovery_call_weekly_skips_when_no_taste_profile(
        self, db_with_phase7, monkeypatch,
    ):
        """No cached taste profile → log warning, exit cleanly, no LLM
        invocation. ``LLMUsage.error_text="no cached taste profile"``.
        """
        from app.models.llm_usage import LLMUsage
        from app.models.vibe import DiscoveryState
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import discovery_call_weekly

        # Seed env BUT with seed_taste_profile=False.
        _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
            seed_taste_profile=False,
        )

        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        db_with_phase7.expire_all()
        row = db_with_phase7.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row.plays_since_last_discovery == 15
        assert row.last_discovery_run_at is None

        usage_rows = db_with_phase7.exec(
            select(LLMUsage).where(
                LLMUsage.purpose.like("discovery_weekly_%")
            )
        ).all()
        skip_rows = [
            r for r in usage_rows
            if "no_taste_profile" in (r.purpose or "")
        ]
        assert len(skip_rows) == 1
        assert skip_rows[0].error_text == "no cached taste profile"

    def test_discovery_call_weekly_invokes_llm_with_correct_purpose_and_max_tokens(
        self, db_with_phase7, monkeypatch,
    ):
        """plays_since_last_discovery=15 → 5 picks requested per D-A3.
        LLM call kwargs: purpose='discovery_weekly',
        max_tokens=DISCOVERY_MAX_TOKENS_FLOOR,
        response_model=DiscoveryPicksResponse.
        """
        from unittest.mock import AsyncMock

        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DISCOVERY_MAX_TOKENS_FLOOR, DiscoveryPick,
            DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=50,
            plays_since_last_discovery=15,
        )

        response = DiscoveryPicksResponse(picks=[
            DiscoveryPick(track_id=env["track_ids"][0], rationale="ok"),
            DiscoveryPick(track_id=env["track_ids"][1], rationale="ok"),
            DiscoveryPick(track_id=env["track_ids"][2], rationale="ok"),
            DiscoveryPick(track_id=env["track_ids"][3], rationale="ok"),
            DiscoveryPick(track_id=env["track_ids"][4], rationale="ok"),
        ])
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        assert call_mock.await_count == 1
        kwargs = call_mock.await_args.kwargs
        assert kwargs["purpose"] == "discovery_weekly"
        assert kwargs["max_tokens"] == DISCOVERY_MAX_TOKENS_FLOOR
        assert kwargs["response_model"] is DiscoveryPicksResponse
        # User prompt mentions "exactly 7" picks (15 plays → 7 picks).
        assert "exactly 7" in kwargs["user_prompt"]

    def test_discovery_call_weekly_writes_picks_to_mirror_with_rationale(
        self, db_with_phase7, monkeypatch,
    ):
        """5 valid picks → 5 SuggestionsMirror rows with LLM-authored rationale."""
        from unittest.mock import AsyncMock

        from app.models.suggestions import SuggestionsMirror
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=10,
            plays_since_last_discovery=15,
        )
        picks_data = [
            DiscoveryPick(track_id=env["track_ids"][i],
                          rationale=f"LLM rationale {i}")
            for i in range(5)
        ]
        response = DiscoveryPicksResponse(picks=picks_data)
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        mirror_rows = db_with_phase7.exec(select(SuggestionsMirror)).all()
        assert len(mirror_rows) == 5
        rationales = {r.rationale for r in mirror_rows}
        assert rationales == {f"LLM rationale {i}" for i in range(5)}

    def test_discovery_call_weekly_filters_hallucinated_track_ids(
        self, db_with_phase7, monkeypatch,
    ):
        """LLM returns picks where 2/5 track_ids are NOT in the pool.
        Only the 3 valid picks are written; the 2 hallucinated IDs are
        filtered; warning logged.
        """
        from unittest.mock import AsyncMock

        from app.models.suggestions import SuggestionsMirror
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        # 3 valid + 2 hallucinated (impossibly high IDs).
        response = DiscoveryPicksResponse(picks=[
            DiscoveryPick(track_id=env["track_ids"][0], rationale="ok-0"),
            DiscoveryPick(track_id=env["track_ids"][1], rationale="ok-1"),
            DiscoveryPick(track_id=env["track_ids"][2], rationale="ok-2"),
            DiscoveryPick(track_id=999_999, rationale="hallucinated-1"),
            DiscoveryPick(track_id=999_998, rationale="hallucinated-2"),
        ])
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        mirror_rows = db_with_phase7.exec(select(SuggestionsMirror)).all()
        assert len(mirror_rows) == 3
        track_ids = {r.track_id for r in mirror_rows}
        assert track_ids == set(env["track_ids"][:3])

    def test_discovery_call_weekly_resets_counter_on_success(
        self, db_with_phase7, monkeypatch,
    ):
        """Pre-seed counter=15. On LLM success: counter == 0,
        last_discovery_run_at is a recent ISO string.
        """
        from unittest.mock import AsyncMock

        from app.models.vibe import DiscoveryState
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        response = DiscoveryPicksResponse(picks=[
            DiscoveryPick(track_id=env["track_ids"][0], rationale="ok"),
        ])
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        db_with_phase7.expire_all()
        row = db_with_phase7.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row.plays_since_last_discovery == 0
        assert row.last_discovery_run_at is not None
        assert row.last_discovery_run_at.startswith("20")

    def test_discovery_call_weekly_does_not_reset_counter_on_failure(
        self, db_with_phase7, monkeypatch,
    ):
        """LLM raises → counter unchanged, last_discovery_run_at still NULL."""
        from unittest.mock import AsyncMock

        from app.models.vibe import DiscoveryState
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import discovery_call_weekly

        _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        call_mock = AsyncMock(side_effect=RuntimeError("network down"))
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        db_with_phase7.expire_all()
        row = db_with_phase7.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row.plays_since_last_discovery == 15
        assert row.last_discovery_run_at is None

    def test_discovery_call_weekly_writes_llmusage_error_row_on_failure(
        self, db_with_phase7, monkeypatch,
    ):
        """LLM raises RuntimeError → LLMUsage row with purpose
        ending in '_error' AND error_text contains 'RuntimeError'+'network'.
        DiscoveryServiceStatus.state=='error'.
        """
        from unittest.mock import AsyncMock

        from app.models.llm_usage import LLMUsage
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryServiceStatus, discovery_call_weekly, get_state,
        )

        # Reset module-singleton state.
        suggestions_discovery._status = DiscoveryServiceStatus()

        _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        call_mock = AsyncMock(side_effect=RuntimeError("network down"))
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        usage_rows = db_with_phase7.exec(
            select(LLMUsage).where(
                LLMUsage.purpose.like("discovery_weekly_%error%")
            )
        ).all()
        assert len(usage_rows) >= 1
        text = usage_rows[0].error_text or ""
        assert "RuntimeError" in text
        assert "network" in text

        st = get_state()
        assert st.state == "error"
        assert "RuntimeError" in (st.last_error or "")

    def test_discovery_call_weekly_handles_cost_breaker_trip(
        self, db_with_phase7, monkeypatch,
    ):
        """check_or_raise raises CostBreakerTrippedError → no LLM call,
        LLMUsage logged with error_text='breaker:...',
        DiscoveryServiceStatus.state=='cost_locked', counter NOT reset.
        """
        from unittest.mock import AsyncMock

        from app.models.llm_usage import LLMUsage
        from app.models.vibe import DiscoveryState
        from app.services import suggestions_discovery
        from app.services.llm_cost_breaker import CostBreakerTrippedError
        from app.services.suggestions_discovery import (
            DiscoveryServiceStatus, discovery_call_weekly, get_state,
        )

        suggestions_discovery._status = DiscoveryServiceStatus()

        _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        call_mock = AsyncMock(side_effect=RuntimeError("should not run"))
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _trip(*a, **kw):
            raise CostBreakerTrippedError(
                "daily_quota_50", "2026-05-16T00:00:00+00:00",
            )
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _trip,
        )

        _run_async(discovery_call_weekly())

        assert call_mock.await_count == 0
        usage_rows = db_with_phase7.exec(
            select(LLMUsage).where(
                LLMUsage.purpose.like("%cost_locked%")
            )
        ).all()
        assert len(usage_rows) >= 1
        assert "breaker" in (usage_rows[0].error_text or "")

        st = get_state()
        assert st.state == "cost_locked"

        db_with_phase7.expire_all()
        row = db_with_phase7.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row.plays_since_last_discovery == 15

    def test_discovery_call_weekly_retries_once_on_max_tokens_truncation_error(
        self, db_with_phase7, monkeypatch,
    ):
        """Blocker #5 — MaxTokensTruncationError is the ONLY signal that
        triggers the doubled-budget retry. Second call sees max_tokens * 2.
        """
        from unittest.mock import AsyncMock

        from app.models.suggestions import SuggestionsMirror
        from app.services import suggestions_discovery
        from app.services.anthropic_client import MaxTokensTruncationError
        from app.services.suggestions_discovery import (
            DISCOVERY_MAX_TOKENS_FLOOR, DiscoveryPick,
            DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        success_response = DiscoveryPicksResponse(picks=[
            DiscoveryPick(track_id=env["track_ids"][0], rationale="ok"),
        ])
        call_mock = AsyncMock(side_effect=[
            MaxTokensTruncationError(
                purpose="discovery_weekly",
                requested_max_tokens=DISCOVERY_MAX_TOKENS_FLOOR,
                truncated_text_length=7900,
            ),
            success_response,
        ])
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        assert call_mock.await_count == 2
        first_kwargs = call_mock.await_args_list[0].kwargs
        second_kwargs = call_mock.await_args_list[1].kwargs
        assert first_kwargs["max_tokens"] == DISCOVERY_MAX_TOKENS_FLOOR
        assert second_kwargs["max_tokens"] == DISCOVERY_MAX_TOKENS_FLOOR * 2

        # Picks from the second (successful) call were written.
        mirror_rows = db_with_phase7.exec(select(SuggestionsMirror)).all()
        assert len(mirror_rows) == 1
        assert mirror_rows[0].track_id == env["track_ids"][0]

    def test_discovery_call_weekly_does_not_retry_on_generic_validation_error(
        self, db_with_phase7, monkeypatch,
    ):
        """Blocker #5 — generic pydantic.ValidationError must NOT trigger
        the retry. Failure path runs.
        """
        from unittest.mock import AsyncMock

        from pydantic import BaseModel, ValidationError

        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import discovery_call_weekly

        # Build a real ValidationError instance.
        class _TmpModel(BaseModel):
            x: int
        try:
            _TmpModel(x="not-an-int")  # type: ignore
        except ValidationError as e:
            ve = e

        _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        call_mock = AsyncMock(side_effect=ve)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        assert call_mock.await_count == 1, (
            "Generic ValidationError must not trigger retry — only "
            "MaxTokensTruncationError does (Blocker #5)"
        )

    def test_discovery_call_weekly_does_not_retry_on_generic_runtime_error(
        self, db_with_phase7, monkeypatch,
    ):
        """Blocker #5 — RuntimeError (network down, etc.) must NOT trigger
        the retry. Exactly one LLM call.
        """
        from unittest.mock import AsyncMock

        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import discovery_call_weekly

        _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        call_mock = AsyncMock(side_effect=RuntimeError("network down"))
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        assert call_mock.await_count == 1, (
            "RuntimeError must not trigger retry — only "
            "MaxTokensTruncationError does (Blocker #5)"
        )

    def test_discovery_call_weekly_does_not_retry_twice_on_repeated_truncation(
        self, db_with_phase7, monkeypatch,
    ):
        """Two MaxTokensTruncationErrors in a row → exit to failure path
        (no third attempt). Counter NOT reset; failure logged.
        """
        from unittest.mock import AsyncMock

        from app.models.vibe import DiscoveryState
        from app.services import suggestions_discovery
        from app.services.anthropic_client import MaxTokensTruncationError
        from app.services.suggestions_discovery import (
            DISCOVERY_MAX_TOKENS_FLOOR, discovery_call_weekly,
        )

        _seed_discovery_environment(
            db_with_phase7, num_candidates=5,
            plays_since_last_discovery=15,
        )
        call_mock = AsyncMock(side_effect=[
            MaxTokensTruncationError(
                purpose="discovery_weekly",
                requested_max_tokens=DISCOVERY_MAX_TOKENS_FLOOR,
                truncated_text_length=7900,
            ),
            MaxTokensTruncationError(
                purpose="discovery_weekly",
                requested_max_tokens=DISCOVERY_MAX_TOKENS_FLOOR * 2,
                truncated_text_length=15800,
            ),
        ])
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )
        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )

        _run_async(discovery_call_weekly())

        assert call_mock.await_count == 2, (
            "Loop must exit to failure path after 2 truncations — "
            "no third attempt (D-C3: no infinite retry)"
        )

        # Counter unchanged.
        db_with_phase7.expire_all()
        row = db_with_phase7.exec(
            select(DiscoveryState).where(DiscoveryState.id == 1)
        ).first()
        assert row.plays_since_last_discovery == 15


# ---------------------------------------------------------------------------
# 260517-nkt Task 3 — discovery_call_weekly wiring: cap mirror BEFORE write
# + push new picks to Plex AFTER write + remove evicted keys symmetrically
# + self-heal on NotFound + skip Plex push when no ManagedPlaylist row.
#
# Bug A: discovery wrote picks to SuggestionsMirror but never to Plex
# (drift). Bug B: with Bug A uncapped, mirror exceeded
# SUGGESTIONS_TARGET_SIZE so maybe_schedule_refill's deficit gate became
# 0 forever and sql_refill never fired.
# ---------------------------------------------------------------------------


def _seed_managed_suggestions_for_discovery(
    db, *, plex_rating_key: str,
):
    """Seed a ManagedPlaylist(kind='suggestions') row for discovery tests."""
    from app.models.vibe import ManagedPlaylist
    from datetime import datetime, timezone

    db.add(ManagedPlaylist(
        kind="suggestions",
        vibe_id=None,
        plex_rating_key=plex_rating_key,
        composer_name="Composer · Suggestions",
        last_pushed_at=datetime.now(timezone.utc).isoformat(),
        track_count=0,
    ))
    db.commit()


def _seed_plex_creds_for_discovery(db):
    """Seed Plex ServiceConfig + encrypted token so _read_plex_creds_sync
    returns non-empty creds."""
    from app.services.settings_service import save_setting

    save_setting(
        session=db,
        service_name="plex",
        url="http://localhost:32400",
        credential="test-token",
    )


def _seed_mirror_rows(
    db, *, count: int, base_added_at: str,
):
    """Seed N existing SuggestionsMirror rows (each pointing at a unique
    Track) with strictly ascending added_at starting from base_added_at.

    Returns the list of seeded plex_rating_keys (oldest-first) so tests can
    assert which ones get evicted.
    """
    from datetime import datetime, timedelta
    from app.models.suggestions import SuggestionsMirror
    from app.models.track import Track

    base = datetime.fromisoformat(base_added_at)
    rks: list = []
    for i in range(count):
        rk = f"seed-rk-{i:03d}"
        t = Track(plex_rating_key=rk, title=f"Seed {i}", artist="SeedArtist")
        db.add(t)
        db.commit()
        db.refresh(t)
        db.add(SuggestionsMirror(
            track_id=t.id,
            position=i,
            # +1 second per row so added_at strictly ascending →
            # eviction order is fully deterministic.
            added_at=(base + timedelta(seconds=i)).isoformat(),
        ))
        db.commit()
        rks.append(rk)
    return rks


class TestDiscoveryCallWeeklyPlexPushAndCap:
    """260517-nkt Task 3 — Bug A (Plex push) + Bug B (mirror cap) wiring.

    Each test mocks AnthropicClient + check_or_raise (as the existing
    TestDiscoveryCallWeekly tests do), and additionally mocks
    update_playlist_items / remove_tracks_from_suggestions_playlist /
    _materialize_suggestions_plex_playlist at the suggestions_discovery
    module attribute layer so we can assert what discovery does (or
    doesn't) call.
    """

    def test_discovery_pushes_new_picks_to_plex(
        self, db_with_phase7, monkeypatch,
    ):
        """Bug A fix: with a ManagedPlaylist(kind='suggestions') row that
        already has plex_rating_key set, discovery calls
        update_playlist_items EXACTLY ONCE with the new picks'
        plex_rating_keys.
        """
        from unittest.mock import AsyncMock, MagicMock
        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=10,
            plays_since_last_discovery=15,
        )
        _seed_managed_suggestions_for_discovery(
            db_with_phase7, plex_rating_key="mp-rk-12345",
        )
        _seed_plex_creds_for_discovery(db_with_phase7)

        # 3 valid picks against the seeded candidate ids.
        picks = [
            DiscoveryPick(track_id=env["track_ids"][i],
                          rationale=f"LLM r{i}")
            for i in range(3)
        ]
        response = DiscoveryPicksResponse(picks=picks)
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )
        update_mock = AsyncMock(return_value=MagicMock())
        remove_mock = AsyncMock(return_value=0)
        monkeypatch.setattr(
            suggestions_discovery, "update_playlist_items", update_mock,
        )
        monkeypatch.setattr(
            suggestions_discovery,
            "remove_tracks_from_suggestions_playlist", remove_mock,
        )

        _run_async(discovery_call_weekly())

        # Plex add called exactly once with the 3 NEW picks' rating keys.
        assert update_mock.await_count == 1
        args = update_mock.await_args.args
        # update_playlist_items(plex_url, plex_token, mp_rk, keys)
        assert args[0] == "http://localhost:32400"
        assert args[1] == "test-token"
        assert args[2] == "mp-rk-12345"
        pushed_keys = args[3]
        assert isinstance(pushed_keys, list)
        # Map seeded track ids -> their plex_rating_keys via env order.
        # _seed_discovery_environment seeds rk=f"cand-{i}".
        expected_keys = [f"cand-{i}" for i in range(3)]
        assert pushed_keys == expected_keys

        # Mirror was below target (10 < TARGET), so no eviction → remove not
        # called (or called with empty list — we don't care which here;
        # the dedicated below-target test pins that behavior).

    def test_discovery_evicts_oldest_when_mirror_at_target(
        self, db_with_phase7, monkeypatch,
    ):
        """Bug B fix: with mirror EXACTLY at SUGGESTIONS_TARGET_SIZE and 3
        new picks incoming, evict_count = TARGET + 3 - TARGET = 3. Post-run
        mirror size stays at TARGET; the 3 OLDEST rating keys are passed
        to the Plex remove helper.
        """
        from unittest.mock import AsyncMock, MagicMock
        from app.services import suggestions_discovery
        from app.services.suggestions_service import (
            SUGGESTIONS_TARGET_SIZE,
            _count_mirror_rows_sync,
        )
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=10,
            plays_since_last_discovery=15,
        )
        _seed_managed_suggestions_for_discovery(
            db_with_phase7, plex_rating_key="mp-rk-12345",
        )
        _seed_plex_creds_for_discovery(db_with_phase7)
        # Mirror exactly at target.
        seed_rks = _seed_mirror_rows(
            db_with_phase7, count=SUGGESTIONS_TARGET_SIZE,
            base_added_at="2025-01-01T00:00:00+00:00",
        )
        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE

        picks = [
            DiscoveryPick(track_id=env["track_ids"][i],
                          rationale=f"LLM r{i}")
            for i in range(3)
        ]
        response = DiscoveryPicksResponse(picks=picks)
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )
        update_mock = AsyncMock(return_value=MagicMock())
        remove_mock = AsyncMock(return_value=0)
        monkeypatch.setattr(
            suggestions_discovery, "update_playlist_items", update_mock,
        )
        monkeypatch.setattr(
            suggestions_discovery,
            "remove_tracks_from_suggestions_playlist", remove_mock,
        )

        _run_async(discovery_call_weekly())

        # Mirror remains at target.
        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE

        # Plex remove called with the 3 oldest rating keys (seed-rk-000,
        # seed-rk-001, seed-rk-002).
        assert remove_mock.await_count == 1
        remove_args = remove_mock.await_args.args
        # remove_tracks_from_suggestions_playlist(url, token, mp_rk, keys)
        assert remove_args[2] == "mp-rk-12345"
        evicted_keys = remove_args[3]
        assert evicted_keys == seed_rks[:3]

    def test_discovery_evicts_overflow_when_mirror_above_target(
        self, db_with_phase7, monkeypatch,
    ):
        """Bug B accumulated case: mirror at TARGET + 10 rows (Bug A's
        pre-fix inflation), 5 new picks incoming → evict_count =
        (TARGET + 10) + 5 - TARGET = 15. Post-run mirror size collapses to
        SUGGESTIONS_TARGET_SIZE; the 15 oldest rating keys are removed
        from Plex.
        """
        from unittest.mock import AsyncMock, MagicMock
        from app.services import suggestions_discovery
        from app.services.suggestions_service import (
            SUGGESTIONS_TARGET_SIZE,
            _count_mirror_rows_sync,
        )
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=10,
            plays_since_last_discovery=15,
        )
        _seed_managed_suggestions_for_discovery(
            db_with_phase7, plex_rating_key="mp-rk-12345",
        )
        _seed_plex_creds_for_discovery(db_with_phase7)
        seed_rks = _seed_mirror_rows(
            db_with_phase7, count=SUGGESTIONS_TARGET_SIZE + 10,
            base_added_at="2025-01-01T00:00:00+00:00",
        )
        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE + 10

        picks = [
            DiscoveryPick(track_id=env["track_ids"][i],
                          rationale=f"LLM r{i}")
            for i in range(5)
        ]
        response = DiscoveryPicksResponse(picks=picks)
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )
        update_mock = AsyncMock(return_value=MagicMock())
        remove_mock = AsyncMock(return_value=0)
        monkeypatch.setattr(
            suggestions_discovery, "update_playlist_items", update_mock,
        )
        monkeypatch.setattr(
            suggestions_discovery,
            "remove_tracks_from_suggestions_playlist", remove_mock,
        )

        _run_async(discovery_call_weekly())

        assert _count_mirror_rows_sync() == SUGGESTIONS_TARGET_SIZE

        assert remove_mock.await_count == 1
        evicted_keys = remove_mock.await_args.args[3]
        # 15 oldest = seed-rk-000 through seed-rk-014.
        assert evicted_keys == seed_rks[:15]

    def test_discovery_does_not_evict_when_mirror_below_target(
        self, db_with_phase7, monkeypatch,
    ):
        """Mirror below target (20 rows + 5 new picks = 25 < TARGET): no
        eviction. Post-run mirror size = 25; Plex remove helper is NOT
        called (or called with empty list — we assert NOT-called for
        a clean signal).
        """
        from unittest.mock import AsyncMock, MagicMock
        from app.services import suggestions_discovery
        from app.services.suggestions_service import _count_mirror_rows_sync
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=10,
            plays_since_last_discovery=15,
        )
        _seed_managed_suggestions_for_discovery(
            db_with_phase7, plex_rating_key="mp-rk-12345",
        )
        _seed_plex_creds_for_discovery(db_with_phase7)
        _seed_mirror_rows(
            db_with_phase7, count=20,
            base_added_at="2025-01-01T00:00:00+00:00",
        )
        assert _count_mirror_rows_sync() == 20

        picks = [
            DiscoveryPick(track_id=env["track_ids"][i],
                          rationale=f"LLM r{i}")
            for i in range(5)
        ]
        response = DiscoveryPicksResponse(picks=picks)
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )
        update_mock = AsyncMock(return_value=MagicMock())
        remove_mock = AsyncMock(return_value=0)
        monkeypatch.setattr(
            suggestions_discovery, "update_playlist_items", update_mock,
        )
        monkeypatch.setattr(
            suggestions_discovery,
            "remove_tracks_from_suggestions_playlist", remove_mock,
        )

        _run_async(discovery_call_weekly())

        # 20 existing + 5 new = 25.
        assert _count_mirror_rows_sync() == 25
        # Add was made.
        assert update_mock.await_count == 1
        # No eviction → no remove call.
        assert remove_mock.await_count == 0

    def test_discovery_self_heals_on_plex_notfound(
        self, db_with_phase7, monkeypatch,
    ):
        """update_playlist_items raises plexapi.NotFound → discovery
        invokes _materialize_suggestions_plex_playlist with the FULL
        current mirror's plex_rating_keys (post-write, post-evict).
        Mirrors the refill_mirror_sql:1036-1054 self-heal idiom exactly.
        """
        from unittest.mock import AsyncMock, MagicMock
        from plexapi import exceptions as _plexex
        from app.services import suggestions_discovery
        from app.services.suggestions_service import _count_mirror_rows_sync
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=10,
            plays_since_last_discovery=15,
        )
        _seed_managed_suggestions_for_discovery(
            db_with_phase7, plex_rating_key="mp-rk-12345",
        )
        _seed_plex_creds_for_discovery(db_with_phase7)
        # 5 pre-existing mirror rows so the post-write mirror has
        # something to materialize from (in addition to the 3 new picks).
        seed_rks = _seed_mirror_rows(
            db_with_phase7, count=5,
            base_added_at="2025-01-01T00:00:00+00:00",
        )

        picks = [
            DiscoveryPick(track_id=env["track_ids"][i],
                          rationale=f"LLM r{i}")
            for i in range(3)
        ]
        response = DiscoveryPicksResponse(picks=picks)
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )
        update_mock = AsyncMock(
            side_effect=_plexex.NotFound("404 Not Found: playlist"),
        )
        materialize_mock = AsyncMock(return_value="new-rk-789")
        remove_mock = AsyncMock(return_value=0)
        monkeypatch.setattr(
            suggestions_discovery, "update_playlist_items", update_mock,
        )
        monkeypatch.setattr(
            suggestions_discovery,
            "_materialize_suggestions_plex_playlist", materialize_mock,
        )
        monkeypatch.setattr(
            suggestions_discovery,
            "remove_tracks_from_suggestions_playlist", remove_mock,
        )

        _run_async(discovery_call_weekly())

        # Materialize called once with full current mirror (post-write).
        assert materialize_mock.await_count == 1
        mat_args = materialize_mock.await_args.args
        assert mat_args[0] == "http://localhost:32400"
        assert mat_args[1] == "test-token"
        full_keys = mat_args[2]
        assert isinstance(full_keys, list)
        # Expected: 5 seeded keys + 3 new pick keys (cand-0..cand-2) =
        # 8 total. Mirror has 8 rows post-write.
        assert _count_mirror_rows_sync() == 8
        expected_keys_set = set(seed_rks) | {f"cand-{i}" for i in range(3)}
        assert set(full_keys) == expected_keys_set

    def test_discovery_skips_plex_push_when_no_managed_playlist_row(
        self, db_with_phase7, monkeypatch, caplog,
    ):
        """No ManagedPlaylist(kind='suggestions') row seeded → discovery
        writes picks to the mirror, logs a warning, and does NOT call
        update_playlist_items. Mirrors refill_mirror_sql:1004-1008.
        """
        import logging
        from unittest.mock import AsyncMock, MagicMock
        from app.services import suggestions_discovery
        from app.services.suggestions_service import _count_mirror_rows_sync
        from app.services.suggestions_discovery import (
            DiscoveryPick, DiscoveryPicksResponse, discovery_call_weekly,
        )

        env = _seed_discovery_environment(
            db_with_phase7, num_candidates=10,
            plays_since_last_discovery=15,
        )
        # NO _seed_managed_suggestions_for_discovery call.
        _seed_plex_creds_for_discovery(db_with_phase7)

        picks = [
            DiscoveryPick(track_id=env["track_ids"][i],
                          rationale=f"LLM r{i}")
            for i in range(3)
        ]
        response = DiscoveryPicksResponse(picks=picks)
        call_mock = AsyncMock(return_value=response)
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        async def _no_op(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _no_op,
        )
        update_mock = AsyncMock(return_value=MagicMock())
        remove_mock = AsyncMock(return_value=0)
        monkeypatch.setattr(
            suggestions_discovery, "update_playlist_items", update_mock,
        )
        monkeypatch.setattr(
            suggestions_discovery,
            "remove_tracks_from_suggestions_playlist", remove_mock,
        )

        with caplog.at_level(
            logging.WARNING, logger="app.services.suggestions_discovery",
        ):
            _run_async(discovery_call_weekly())

        # Mirror still got the 3 new picks (write happened before push).
        assert _count_mirror_rows_sync() == 3
        # Plex push helpers were NOT called.
        assert update_mock.await_count == 0
        assert remove_mock.await_count == 0
        # Warning about missing ManagedPlaylist was emitted.
        log_text = caplog.text.lower()
        assert (
            "no managedplaylist" in log_text
            or "skipping plex push" in log_text
        )


class TestSuggestionsDiscoveryAstShape:
    def test_no_session_outside_sync_helper_in_suggestions_discovery(self):
        """Phase 5 D-09 invariant — every ``Session(get_engine())`` call in
        ``app/services/suggestions_discovery.py`` lives inside a function
        whose name ends with ``_sync``. Mirrors
        tests/test_suggestions_service.py::TestSuggestionsServiceAstShape.
        """
        path = (
            Path(__file__).parent.parent
            / "app"
            / "services"
            / "suggestions_discovery.py"
        )
        source = path.read_text()
        tree = ast.parse(source)

        violations: list = []

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            func_name = node.name
            for child in ast.walk(node):
                if not isinstance(child, ast.Call):
                    continue
                if not isinstance(child.func, ast.Name):
                    continue
                if child.func.id != "Session":
                    continue
                if not func_name.endswith("_sync"):
                    violations.append(
                        f"Session() at line {child.lineno} inside "
                        f"non-_sync function {func_name!r} — Phase 5 "
                        f"D-09 violation"
                    )

        assert violations == [], (
            "Phase 5 D-09 invariant violated in "
            "app/services/suggestions_discovery.py:\n"
            + "\n".join(violations)
        )


# ---------------------------------------------------------------------------
# Phase 7.1 Plan 04 GAP-01 — per-prompt token estimator regression tests.
# NAS UAT 2026-05-16 — discovery_call_weekly raised BadRequestError
# ("prompt is too long: 202027 tokens > 200000 maximum"). The trimmer in
# discovery_call_weekly bounds prompt size via a conservative chars/3.5
# token estimate, halving the candidate list iteratively until the estimate
# fits under DISCOVERY_PROMPT_TOKEN_CEILING. The trimmer runs ONCE before
# the retry loop; the retry loop only adjusts max_tokens, never re-trims
# candidates.
# ---------------------------------------------------------------------------


class TestDiscoveryPromptSize:
    """GAP-01 (Plan 04) — defensive INPUT-side prompt-size bound.

    Two complementary controls:
      1. DISCOVERY_CANDIDATE_LIMIT (Task 1) caps candidate pool row count.
      2. DISCOVERY_PROMPT_TOKEN_CEILING + DISCOVERY_CHARS_PER_TOKEN_RATIO
         (this class) bound the assembled-prompt size.
    Belt-and-suspenders: LIMIT alone is insufficient if metadata grows;
    ceiling alone is insufficient because a zero-LIMIT query would consume
    DB memory before the trimmer ever ran.
    """

    def _seed_n_candidates(self, db, n: int):
        """Insert ``n`` Track rows with PADDED titles (oldest-first by id
        when last_viewed_at is identical) + the DiscoveryState + a
        TasteProfile row. The padding inflates per-track chars so the
        trimmer engages on a ~10K library.

        Mirrors ``_seed_discovery_environment`` (line 553) for the
        TasteProfile fields exactly — id=1, rated_track_count=50,
        summary_text=..., computed_at=... — verified against
        app/models/taste_profile.py.
        """
        from datetime import datetime, timedelta, timezone

        from app.models.taste_profile import TasteProfile
        from app.models.track import Track
        from app.models.vibe import DiscoveryState

        now = datetime.now(timezone.utc)
        for i in range(n):
            db.add(Track(
                plex_rating_key=f"prompt-cand-{i}",
                title=(f"Candidate Title {i} " + ("x" * 40)),
                artist=f"Artist {i}",
                last_viewed_at=(now - timedelta(days=100 + i)).isoformat(),
            ))
        db.commit()
        db.add(DiscoveryState(
            id=1,
            plays_since_last_discovery=15,
            last_discovery_run_at=None,
        ))
        db.add(TasteProfile(
            id=1,
            rated_track_count=50,
            summary_text="The user enjoys energetic guitar-driven tracks.",
            computed_at=now.isoformat(),
        ))
        db.commit()

    def test_discovery_prompt_token_ceiling_constant_pinned(self):
        """GAP-01 — DISCOVERY_PROMPT_TOKEN_CEILING == 150_000 (int)."""
        from app.services.suggestions_discovery import (
            DISCOVERY_PROMPT_TOKEN_CEILING,
        )
        assert isinstance(DISCOVERY_PROMPT_TOKEN_CEILING, int)
        assert DISCOVERY_PROMPT_TOKEN_CEILING == 150_000

    def test_discovery_chars_per_token_ratio_constant_pinned(self):
        """GAP-01 — DISCOVERY_CHARS_PER_TOKEN_RATIO == 3.5 (float).
        Conservative low-end estimate (Anthropic tokenizer averages
        ~3.5-4 chars/token for English + structured data).
        """
        from app.services.suggestions_discovery import (
            DISCOVERY_CHARS_PER_TOKEN_RATIO,
        )
        assert isinstance(DISCOVERY_CHARS_PER_TOKEN_RATIO, float)
        assert DISCOVERY_CHARS_PER_TOKEN_RATIO == 3.5

    def test_small_prompt_not_trimmed(
        self, db_with_phase7, monkeypatch, caplog,
    ):
        """Small candidate pool (5 tracks) → prompt fits under ceiling
        without trimming. Captured user_prompt matches the un-trimmed
        build; no 'trimming candidate pool' warning is logged.
        """
        import logging
        from unittest.mock import AsyncMock

        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryPick,
            DiscoveryPicksResponse,
            _build_discovery_user_prompt,
            discovery_call_weekly,
        )

        _seed_discovery_environment(db_with_phase7, num_candidates=5)

        # Cost breaker passes.
        async def _ok(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _ok,
        )

        call_mock = AsyncMock(return_value=DiscoveryPicksResponse(picks=[]))
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        caplog.set_level(
            logging.WARNING,
            logger="app.services.suggestions_discovery",
        )
        _run_async(discovery_call_weekly())

        assert call_mock.await_count == 1
        captured_prompt = call_mock.await_args.kwargs["user_prompt"]
        # 5 tracks ≈ well under 150K chars → 150K/3.5 = 42.8K tokens.
        assert (
            len(captured_prompt) / 3.5
        ) <= 150_000, "5-track prompt unexpectedly exceeds ceiling"

        # No 'trimming candidate pool' warning emitted.
        trim_records = [
            r for r in caplog.records
            if "trimming candidate pool" in r.getMessage()
        ]
        assert trim_records == [], (
            "5-track prompt should not trigger the trimmer; got: "
            + repr([r.getMessage() for r in trim_records])
        )

    def _patch_full_pool(self, monkeypatch, suggestions_discovery):
        """Force ``compute_discovery_eligible`` to return the full pool
        (10_000 rows) instead of the SQL-capped 200.

        Python default-arg semantics bind ``limit=DISCOVERY_CANDIDATE_LIMIT``
        at function-definition time, so simply
        ``monkeypatch.setattr(suggestions_discovery,
        "DISCOVERY_CANDIDATE_LIMIT", 10_000)`` does NOT affect existing
        function default args. We patch the async accessor itself with
        an explicit ``limit=10_000`` pass-through. This is the
        belt-and-suspenders monkeypatch step plan-checker concern #3
        called out — it explicitly raises the LIMIT so the trimmer test
        cannot pass for the wrong reason (e.g. by the SQL LIMIT alone
        capping the pool at 200 and the trimmer never running).
        """
        import asyncio as _asyncio

        async def _full_pool(unplayed_days=90, limit=10_000):
            return await _asyncio.to_thread(
                suggestions_discovery._read_discovery_eligible_sync,
                unplayed_days, 10_000,
            )
        monkeypatch.setattr(
            suggestions_discovery,
            "compute_discovery_eligible",
            _full_pool,
        )

    def test_oversize_prompt_trimmed_until_under_ceiling(
        self, db_with_phase7, monkeypatch, caplog,
    ):
        """GAP-01 cold-start scenario — seed 10_000 candidates, raise
        the effective candidate pool to 10_000 (via the
        ``_patch_full_pool`` helper that explicitly passes
        ``limit=10_000`` through to ``_read_discovery_eligible_sync``),
        and assert the final prompt fits under 150K tokens.

        Crucially also asserts a WARNING log with "trimming candidate
        pool" is emitted with pre/post counts, so the test cannot pass
        for the wrong reason (e.g. if the SQL LIMIT alone trimmed the
        pool down to 200 before the trimmer ran). This is the
        plan-checker concern #3 acceptance criterion: the
        ``DISCOVERY_CANDIDATE_LIMIT`` raise step MUST be explicit so
        the test cannot accidentally pass via the SQL cap.
        """
        import logging
        from unittest.mock import AsyncMock

        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryPicksResponse,
            discovery_call_weekly,
        )

        self._seed_n_candidates(db_with_phase7, n=10_000)
        # Explicit DISCOVERY_CANDIDATE_LIMIT raise (plan-checker
        # concern #3 — without this the SQL LIMIT alone would cap the
        # pool at 200 and the trimmer would never engage).
        self._patch_full_pool(monkeypatch, suggestions_discovery)

        async def _ok(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _ok,
        )

        call_mock = AsyncMock(return_value=DiscoveryPicksResponse(picks=[]))
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        caplog.set_level(
            logging.WARNING,
            logger="app.services.suggestions_discovery",
        )
        _run_async(discovery_call_weekly())

        # Verify trimmer engaged.
        trim_records = [
            r for r in caplog.records
            if "trimming candidate pool" in r.getMessage()
        ]
        assert trim_records, (
            "10K-track scenario must emit at least one "
            "'trimming candidate pool' warning; got "
            f"caplog records: {[r.getMessage() for r in caplog.records]}"
        )

        # Final prompt under ceiling.
        assert call_mock.await_count == 1
        captured_prompt = call_mock.await_args.kwargs["user_prompt"]
        estimated_tokens = len(captured_prompt) / 3.5
        assert estimated_tokens <= 150_000, (
            f"Final prompt estimate {estimated_tokens:.0f} tokens "
            f"exceeds ceiling 150_000"
        )

    def test_trimmed_prompt_preserves_oldest_first(
        self, db_with_phase7, monkeypatch, caplog,
    ):
        """End-to-end check that the trimmer (Task 2) keeps the oldest-
        played tracks (sorted first by Task 1's SQL ORDER BY) and drops
        the youngest. Drives the full SQL + trimmer chain.

        Note: the ``_seed_n_candidates`` helper assigns
        ``last_viewed_at = now - timedelta(days=100 + i)`` so HIGHER i
        means OLDER (further in the past) — last_viewed_at ASC puts
        higher-i tracks first. After trimming, the surviving tracks must
        include the oldest (highest i) and exclude the youngest
        (lowest i).
        """
        import logging
        from unittest.mock import AsyncMock

        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryPicksResponse,
            discovery_call_weekly,
        )

        self._seed_n_candidates(db_with_phase7, n=10_000)
        # Explicit DISCOVERY_CANDIDATE_LIMIT raise (plan-checker
        # concern #3 — same rationale as above).
        self._patch_full_pool(monkeypatch, suggestions_discovery)

        async def _ok(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _ok,
        )

        call_mock = AsyncMock(return_value=DiscoveryPicksResponse(picks=[]))
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        caplog.set_level(
            logging.WARNING,
            logger="app.services.suggestions_discovery",
        )
        _run_async(discovery_call_weekly())

        assert call_mock.await_count == 1
        captured_prompt = call_mock.await_args.kwargs["user_prompt"]

        # The seed helper assigns title "Candidate Title {i}" — the
        # i=9999 row is OLDEST (now-10099d) and i=0 is YOUNGEST
        # (now-100d). After trimming, oldest survives and youngest is
        # dropped. The title is the unique marker visible inside the
        # rendered user_prompt.
        assert "Candidate Title 9999 " in captured_prompt, (
            "Oldest-played track (i=9999) should survive trimming"
        )
        assert "Candidate Title 0 " not in captured_prompt, (
            "Youngest-played track (i=0) should have been trimmed; "
            "found unexpected reference in user_prompt"
        )

    def test_trimmer_halts_at_pick_count(
        self, db_with_phase7, monkeypatch, caplog,
    ):
        """Pathological prompt builder (always returns >150K-token chars)
        forces the trimmer to keep halving. The bounded-retry surface
        requires the trimmer to halt at ``len(candidates) <= pick_count``
        rather than loop forever — locks in the safety floor.

        Asserts an ERROR log is emitted and the function still calls the
        LLM with whatever it has (does not infinite-loop, does not
        raise).
        """
        import logging
        from unittest.mock import AsyncMock

        from app.services import suggestions_discovery
        from app.services.suggestions_discovery import (
            DiscoveryPicksResponse,
            discovery_call_weekly,
        )

        # 10 candidates is well above pick_count (5 for plays=15).
        _seed_discovery_environment(
            db_with_phase7, num_candidates=10,
            plays_since_last_discovery=15,
        )

        # Pathological _build_discovery_user_prompt always returns >150K
        # tokens worth of chars (600K chars / 3.5 ≈ 171K tokens).
        monkeypatch.setattr(
            suggestions_discovery,
            "_build_discovery_user_prompt",
            lambda *a, **k: "x" * 600_000,
        )

        async def _ok(*a, **kw):
            return None
        monkeypatch.setattr(
            suggestions_discovery, "check_or_raise", _ok,
        )

        call_mock = AsyncMock(return_value=DiscoveryPicksResponse(picks=[]))
        monkeypatch.setattr(
            suggestions_discovery, "AnthropicClient",
            _make_fake_anthropic_client(call_mock),
        )

        caplog.set_level(
            logging.ERROR,
            logger="app.services.suggestions_discovery",
        )
        # MUST NOT infinite-loop or raise.
        _run_async(discovery_call_weekly())

        # LLM was still called with the pathological prompt.
        assert call_mock.await_count == 1

        # ERROR record from the halt-at-pick-count branch.
        halt_records = [
            r for r in caplog.records
            if r.levelno >= logging.ERROR
            and "exceeds ceiling" in r.getMessage()
            and "minimum candidate count" in r.getMessage()
        ]
        assert halt_records, (
            "Trimmer halt-at-pick-count branch must log an ERROR; got: "
            f"{[r.getMessage() for r in caplog.records]}"
        )


class TestSuggestionsDiscoveryMaxTokensGuard:
    """Phase 7.1 SUGG-14 — defensive max_tokens sizing on the weekly
    discovery LLM call.

    The truncation pitfall from quick task 260514-e6w must not recur in
    the new module. The hotfix introduced this AST pattern for
    ``app/services/suggestions_service.py``; we re-apply it to the new
    ``app/services/suggestions_discovery.py`` module which is the only
    place an Anthropic call now lives outside legacy / debug code.
    """

    def _module_path(self) -> Path:
        return (
            Path(__file__).parent.parent
            / "app"
            / "services"
            / "suggestions_discovery.py"
        )

    def test_no_hardcoded_max_tokens_2000_in_suggestions_discovery(self):
        """No literal ``max_tokens=2000`` may appear as a keyword arg.

        AST (not grep) so docstrings / comments mentioning the value
        historically do not trip the assertion.
        """
        source = self._module_path().read_text()
        tree = ast.parse(source)

        violations: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg != "max_tokens":
                    continue
                if (
                    isinstance(kw.value, ast.Constant)
                    and kw.value.value == 2000
                ):
                    violations.append(
                        f"max_tokens=2000 literal at line "
                        f"{kw.value.lineno}"
                    )

        assert violations == [], (
            "SUGG-14 violation: forbidden max_tokens=2000 literal "
            "found in app/services/suggestions_discovery.py "
            "(lesson from quick task 260514-e6w):\n"
            + "\n".join(violations)
        )

    def test_no_max_tokens_below_floor_in_suggestions_discovery(self):
        """Any int literal max_tokens MUST be >= DISCOVERY_MAX_TOKENS_FLOOR.

        Catches accidental downsizing to 4000 / 6000 etc. Symbolic
        references (max_tokens=DISCOVERY_MAX_TOKENS_FLOOR or
        max_tokens=current_max_tokens) are NOT flagged — AST cannot
        evaluate symbolic values without execution; symbolic references
        are the preferred pattern anyway.
        """
        from app.services.suggestions_discovery import (
            DISCOVERY_MAX_TOKENS_FLOOR,
        )

        source = self._module_path().read_text()
        tree = ast.parse(source)

        violations: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg != "max_tokens":
                    continue
                if (
                    isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, int)
                    and kw.value.value < DISCOVERY_MAX_TOKENS_FLOOR
                ):
                    violations.append(
                        f"max_tokens={kw.value.value} literal at line "
                        f"{kw.value.lineno} is below "
                        f"DISCOVERY_MAX_TOKENS_FLOOR "
                        f"({DISCOVERY_MAX_TOKENS_FLOOR})"
                    )

        assert violations == [], (
            "SUGG-14 violation: max_tokens literal below floor in "
            "app/services/suggestions_discovery.py:\n"
            + "\n".join(violations)
        )

    def test_all_sql_helpers_called_via_to_thread(self):
        """Phase 5 D-09 — every direct call to a ``_*_sync`` helper inside
        an ``async def`` function must be the ``func`` argument of an
        ``asyncio.to_thread(...)`` (or bare ``to_thread(...)``) call.

        Catches the regression where someone writes
        ``await _read_X_sync()`` inside an async handler — which would
        block the event loop because ``_read_X_sync`` is a sync function.
        """
        source = self._module_path().read_text()
        tree = ast.parse(source)

        # Collect all async functions in the module.
        async_funcs = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.AsyncFunctionDef)
        ]

        violations: list[str] = []
        for fn in async_funcs:
            for child in ast.walk(fn):
                if not isinstance(child, ast.Call):
                    continue
                # We only care about direct calls to a name ending
                # in ``_sync``.
                func = child.func
                called_name = None
                if isinstance(func, ast.Name):
                    called_name = func.id
                elif isinstance(func, ast.Attribute):
                    called_name = func.attr
                if called_name is None or not called_name.endswith("_sync"):
                    continue

                # The call is allowed if it is the FIRST positional
                # argument of an asyncio.to_thread(...) (or to_thread)
                # call — i.e. the parent Call whose .args[0] is this
                # node, with parent.func being to_thread.
                parent_is_to_thread = False
                for parent in ast.walk(tree):
                    if not isinstance(parent, ast.Call):
                        continue
                    if not parent.args:
                        continue
                    parent_func = parent.func
                    is_to_thread = (
                        (isinstance(parent_func, ast.Attribute)
                         and parent_func.attr == "to_thread")
                        or (isinstance(parent_func, ast.Name)
                            and parent_func.id == "to_thread")
                    )
                    if not is_to_thread:
                        continue
                    if parent.args[0] is func:
                        parent_is_to_thread = True
                        break
                if not parent_is_to_thread:
                    violations.append(
                        f"_*_sync helper {called_name!r} called "
                        f"directly inside async function "
                        f"{fn.name!r} at line {child.lineno} — "
                        f"must be wrapped in asyncio.to_thread(...)"
                    )

        assert violations == [], (
            "Phase 5 D-09 violation in "
            "app/services/suggestions_discovery.py:\n"
            + "\n".join(violations)
        )


class TestArtistSpreadSample:
    """261128-ee3 — weekly discovery pool is random + artist-spread, not
    the same lowest-id 200 tracks every week."""

    @staticmethod
    def _cands(n_artists, per_artist):
        return [
            {"track_id": a * 100 + t, "artist": f"Artist{a}"}
            for a in range(n_artists) for t in range(per_artist)
        ]

    def test_caps_per_artist_and_preserves_input_order(self):
        import random
        from app.services.suggestions_discovery import _artist_spread_sample

        cands = self._cands(50, 10)
        out = _artist_spread_sample(cands, 100, rng=random.Random(1))
        assert len(out) == 100
        artists = [c["artist"] for c in out]
        assert max(artists.count(a) for a in set(artists)) == 2
        positions = [cands.index(c) for c in out]
        assert positions == sorted(positions)

    def test_varies_between_runs(self):
        import random
        from app.services.suggestions_discovery import _artist_spread_sample

        cands = self._cands(300, 3)
        a = _artist_spread_sample(cands, 200, rng=random.Random(1))
        b = _artist_spread_sample(cands, 200, rng=random.Random(2))
        assert {c["track_id"] for c in a} != {c["track_id"] for c in b}

    def test_relaxes_cap_when_pool_is_artist_poor(self):
        import random
        from app.services.suggestions_discovery import _artist_spread_sample

        cands = self._cands(2, 50)
        out = _artist_spread_sample(cands, 30, rng=random.Random(3))
        assert len(out) == 30
