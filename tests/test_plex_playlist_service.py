"""Phase 6 Plan 02 plex_playlist_service tests (D-24, D-27, OPS-06; VIBE-04, VIBE-12).

Tests cover:
- create_playlist persists ManagedPlaylist row + rejects missing Composer · prefix.
- update_playlist_items is additive only (Pitfall 5) and runs the post-push
  re-fetch verify (Pitfall 6 / VIBE-12).
- is_managed_playlist DB-side dual-marker check (D-27).
- remove_from_playlist single-track removal pre-flight check.
- archive_playlist renames + deletes ManagedPlaylist row (D-21).
- rename_playlist enforces Composer · prefix.

PlexServer is mocked at the boundary via monkeypatch.setattr —
``app.services.plex_playlist_service.PlexServer = FakePlexServer``.
"""
from __future__ import annotations

from typing import Generator
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, SQLModel, select


# ---------------------------------------------------------------------------
# Fake PlexServer + FakePlaylist + FakeTrack
# ---------------------------------------------------------------------------

class FakeTrack:
    def __init__(self, rating_key: str):
        self.ratingKey = rating_key


class FakePlaylist:
    def __init__(self, rating_key: str, title: str, items: list):
        self.ratingKey = rating_key
        self.title = title
        self._items = list(items)
        self.add_calls = []
        self.remove_calls = []
        self.edit_title_calls = []

    def items(self):
        return list(self._items)

    def addItems(self, items_to_add):
        self.add_calls.append(list(items_to_add))
        for it in items_to_add:
            self._items.append(it)

    def removeItems(self, items_to_remove):
        self.remove_calls.append(list(items_to_remove))
        keys_to_remove = {it.ratingKey for it in items_to_remove}
        self._items = [it for it in self._items if it.ratingKey not in keys_to_remove]

    def editTitle(self, new_title):
        self.edit_title_calls.append(new_title)
        self.title = new_title


class FakePlexServer:
    """Class fixture: subclasses tweak _playlists / _tracks before instantiation."""
    _playlists: dict = {}
    _tracks: dict = {}
    _create_returns_key: str = "999"
    _drop_keys_on_create: set = set()
    _drop_keys_on_addItems: set = set()

    def __init__(self, url, token, timeout=30):
        self.url = url
        self.token = token

    def fetchItem(self, key):
        # Either a playlist (when called with a playlist's ratingKey) or a track.
        key = str(key)
        if key in self._playlists:
            return self._playlists[key]
        if key in self._tracks:
            return self._tracks[key]
        raise KeyError(f"FakePlexServer.fetchItem: unknown key {key}")

    def fetchItems(self, path_or_keys):
        # Accepts either a path like /library/metadata/k1,k2,k3 or list of keys.
        if isinstance(path_or_keys, str) and "/" in path_or_keys:
            key_str = path_or_keys.rstrip("/").split("/")[-1]
            keys = key_str.split(",")
        elif isinstance(path_or_keys, str):
            keys = path_or_keys.split(",")
        else:
            keys = [str(k) for k in path_or_keys]
        return [self._tracks[str(k)] for k in keys if str(k) in self._tracks]

    def createPlaylist(self, title, items):
        # On success, register the new playlist with the configured key.
        actual_items = [
            it for it in items
            if it.ratingKey not in type(self)._drop_keys_on_create
        ]
        new = FakePlaylist(
            rating_key=type(self)._create_returns_key,
            title=title,
            items=actual_items,
        )
        type(self)._playlists[type(self)._create_returns_key] = new
        return new


@pytest.fixture
def fake_plex_module(monkeypatch):
    """Monkeypatch PlexServer in plex_playlist_service to use a fresh FakePlexServer subclass."""
    # Make a fresh subclass for each test so state doesn't leak.
    class _FreshFakePlex(FakePlexServer):
        _playlists = {}
        _tracks = {}
        _create_returns_key = "999"
        _drop_keys_on_create = set()
        _drop_keys_on_addItems = set()

    monkeypatch.setattr(
        "app.services.plex_playlist_service.PlexServer",
        _FreshFakePlex,
    )
    return _FreshFakePlex


@pytest.fixture
def db_with_phase6(test_engine) -> Generator[Session, None, None]:
    from app.models.settings import ServiceConfig  # noqa: F401
    from app.models.track import SyncState, Track  # noqa: F401
    from app.models.event_log import EventLog  # noqa: F401
    from app.models.llm_usage import LLMUsage  # noqa: F401
    from app.models.taste_profile import TasteProfile  # noqa: F401
    from app.models.vibe import (  # noqa: F401
        ManagedPlaylist,
        SetupState,
        TrackVibe,
        Vibe,
    )

    SQLModel.metadata.create_all(test_engine)
    with Session(test_engine) as session:
        yield session
    SQLModel.metadata.drop_all(test_engine)


# ---------------------------------------------------------------------------
# Test 1: create_playlist persists ManagedPlaylist row.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_create_playlist_persists_managed_playlist_row(db_with_phase6, fake_plex_module):
    fake_plex_module._tracks = {
        "10": FakeTrack("10"),
        "11": FakeTrack("11"),
        "12": FakeTrack("12"),
    }
    fake_plex_module._create_returns_key = "999"

    from app.models.vibe import ManagedPlaylist
    from app.services.plex_playlist_service import create_playlist

    new_key = await create_playlist(
        plex_url="http://plex.local",
        plex_token="token-X",
        name="Composer · Test",
        rating_keys=["10", "11", "12"],
    )
    assert new_key == "999"

    from app.database import get_engine
    with Session(get_engine()) as fresh:
        row = fresh.exec(
            select(ManagedPlaylist).where(ManagedPlaylist.plex_rating_key == "999")
        ).first()
        assert row is not None
        assert row.kind == "vibe"
        assert row.composer_name == "Composer · Test"
        assert row.track_count == 3
        assert row.last_pushed_at is not None


# ---------------------------------------------------------------------------
# Test 2: create_playlist rejects missing Composer · prefix
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_create_playlist_rejects_missing_composer_prefix(db_with_phase6, fake_plex_module):
    fake_plex_module._tracks = {"10": FakeTrack("10")}
    from app.services.plex_playlist_service import create_playlist

    with pytest.raises(ValueError, match="Composer · "):
        await create_playlist(
            plex_url="http://plex.local",
            plex_token="token-X",
            name="Just A Name",
            rating_keys=["10"],
        )


# ---------------------------------------------------------------------------
# Test 3: update_playlist_items is additive only (Pitfall 5)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_update_playlist_items_is_additive_only(db_with_phase6, fake_plex_module):
    """desired={b, d, e} on current={a, b, c} → addItems called with [d, e] only.

    Tracks `a` and `c` MUST stay (Pitfall 5 — never remove user-added tracks).
    """
    # Real Plex rating keys are integers; use numeric strings so int() casts
    # succeed (the production code path passes these through int() before
    # fetchItem — see plex_playlist_service.py:_playlist_key_int).
    fake_plex_module._tracks = {
        k: FakeTrack(k) for k in ("101", "102", "103", "104", "105")
    }
    pl = FakePlaylist(
        rating_key="500",
        title="Composer · Workout",
        items=[FakeTrack("101"), FakeTrack("102"), FakeTrack("103")],
    )
    fake_plex_module._playlists = {"500": pl}

    # Persist ManagedPlaylist row so dual-marker check passes.
    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="500",
            composer_name="Composer · Workout",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import update_playlist_items

    result = await update_playlist_items(
        plex_url="http://plex.local",
        plex_token="token-X",
        playlist_rating_key="500",
        desired_rating_keys=["102", "104", "105"],
    )

    # addItems was invoked once with [104, 105] (NOT [101, 103] removal).
    assert len(pl.add_calls) == 1
    added_keys = sorted(t.ratingKey for t in pl.add_calls[0])
    assert added_keys == ["104", "105"]
    # No removeItems calls.
    assert pl.remove_calls == []

    assert sorted(result.added) == ["104", "105"]
    assert "102" in result.unchanged
    # 101 and 103 are not in desired BUT they remain in the playlist (additive only).


# ---------------------------------------------------------------------------
# Test 4: post-push verify finds silently_dropped (Pitfall 6 / VIBE-12)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_update_playlist_items_post_push_verify_finds_silently_dropped(
    db_with_phase6, fake_plex_module
):
    """addItems succeeds but post-push re-fetch shows 205 missing → silently_dropped=[205]."""
    # Real Plex rating keys are integers (production code casts via int() before
    # fetchItem); use numeric strings here so the cast succeeds.
    fake_plex_module._tracks = {k: FakeTrack(k) for k in ("201", "202", "203", "204", "205")}
    pl = FakePlaylist(
        rating_key="600",
        title="Composer · Late Night",
        items=[FakeTrack("201"), FakeTrack("202"), FakeTrack("203")],
    )

    # Override addItems on this specific instance to drop 205.
    original_add = pl.addItems
    def _add_drop_205(items_to_add):
        # Skip any item whose ratingKey is "205"
        actually_added = [it for it in items_to_add if it.ratingKey != "205"]
        original_add(actually_added)
    pl.addItems = _add_drop_205

    fake_plex_module._playlists = {"600": pl}

    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="600",
            composer_name="Composer · Late Night",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import update_playlist_items

    result = await update_playlist_items(
        plex_url="http://plex.local",
        plex_token="token-X",
        playlist_rating_key="600",
        desired_rating_keys=["202", "204", "205"],
    )

    # 205 was silently dropped on first push; retry tried again and still missing.
    assert "205" in result.silently_dropped
    assert "205" in result.retried


# ---------------------------------------------------------------------------
# Test 5: pre-flight blocks unmanaged playlists (D-27 / OPS-06 / Pitfall 20)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_update_playlist_items_pre_flight_blocks_unmanaged(db_with_phase6, fake_plex_module):
    """is_managed_playlist returns False → update_playlist_items raises PermissionError."""
    fake_plex_module._tracks = {"x": FakeTrack("x")}
    fake_plex_module._playlists = {
        "777": FakePlaylist("777", "Some Random Playlist", [])
    }
    # No ManagedPlaylist row inserted — dual-marker check fails.

    from app.services.plex_playlist_service import update_playlist_items

    with pytest.raises(PermissionError, match="OPS-06|Pitfall 20"):
        await update_playlist_items(
            plex_url="http://plex.local",
            plex_token="token-X",
            playlist_rating_key="777",
            desired_rating_keys=["x"],
        )


# ---------------------------------------------------------------------------
# Test 6: is_managed_playlist DB row check
# ---------------------------------------------------------------------------
def test_is_managed_playlist_checks_db_row(db_with_phase6):
    """Without a ManagedPlaylist row → False; insert one → True."""
    from app.models.vibe import ManagedPlaylist
    from app.services.plex_playlist_service import is_managed_playlist

    assert is_managed_playlist("555") is False

    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="555",
            composer_name="Composer · X",
        )
    )
    db_with_phase6.commit()

    assert is_managed_playlist("555") is True


# ---------------------------------------------------------------------------
# Test 7: remove_from_playlist pre-flight blocks unmanaged
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_remove_from_playlist_pre_flight_blocks_unmanaged(db_with_phase6, fake_plex_module):
    fake_plex_module._tracks = {"x": FakeTrack("x")}
    fake_plex_module._playlists = {"888": FakePlaylist("888", "Random", [FakeTrack("x")])}

    from app.services.plex_playlist_service import remove_from_playlist

    with pytest.raises(PermissionError, match="OPS-06|Pitfall 20"):
        await remove_from_playlist(
            plex_url="http://plex.local",
            plex_token="token-X",
            playlist_rating_key="888",
            rating_key="x",
        )


# ---------------------------------------------------------------------------
# Test 8: archive_playlist renames + deletes ManagedPlaylist row (D-21)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_archive_playlist_renames_with_archived_suffix(db_with_phase6, fake_plex_module):
    pl = FakePlaylist("700", "Composer · Workout", [])
    fake_plex_module._playlists = {"700": pl}

    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="700",
            composer_name="Composer · Workout",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import archive_playlist

    await archive_playlist(
        plex_url="http://plex.local",
        plex_token="token-X",
        playlist_rating_key="700",
        current_name="Composer · Workout",
    )
    assert pl.edit_title_calls == ["Composer · Workout (archived)"]

    from app.database import get_engine
    with Session(get_engine()) as fresh:
        row = fresh.exec(
            select(ManagedPlaylist).where(ManagedPlaylist.plex_rating_key == "700")
        ).first()
        assert row is None, "ManagedPlaylist row must be deleted on archive (D-21)"


# ---------------------------------------------------------------------------
# Phase 6.2 Plan 02 Task 1 — archive_playlist suffix kwarg (WIZ-08 / D-26).
#
# T5 regression guard: default suffix is "(archived)" so the Phase 6.1
# first-deploy migration's 4-arg call site in app/main.py continues working
# byte-identically (the migration renames to "<name> (archived)").
#
# WIZ-08 caller (Plan 02 Task 2) passes a date-stamped suffix
# "(archived YYYY-MM-DD)" to avoid Plex playlist name collisions on
# repeated wizard resets.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_archive_playlist_default_suffix_unchanged(db_with_phase6, fake_plex_module):
    """T5 / Phase 6.1 migration regression: 4-arg call (no suffix kwarg)
    MUST still rename to "<current_name> (archived)" byte-identically.
    """
    pl = FakePlaylist("710", "Composer · MigrationTarget", [])
    fake_plex_module._playlists = {"710": pl}

    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="710",
            composer_name="Composer · MigrationTarget",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import archive_playlist

    # 4-arg signature (the Phase 6.1 migration shape) — no suffix kwarg.
    await archive_playlist(
        "http://plex.local",
        "token-X",
        "710",
        "Composer · MigrationTarget",
    )
    assert pl.edit_title_calls == ["Composer · MigrationTarget (archived)"]


@pytest.mark.asyncio
async def test_archive_playlist_custom_suffix(db_with_phase6, fake_plex_module):
    """WIZ-08 / D-26: caller-supplied suffix is used verbatim."""
    pl = FakePlaylist("720", "Composer · Workout", [])
    fake_plex_module._playlists = {"720": pl}

    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="720",
            composer_name="Composer · Workout",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import archive_playlist

    await archive_playlist(
        plex_url="http://plex.local",
        plex_token="token-X",
        playlist_rating_key="720",
        current_name="Composer · Workout",
        suffix="(archived 2026-05-12)",
    )
    assert pl.edit_title_calls == ["Composer · Workout (archived 2026-05-12)"]


@pytest.mark.asyncio
async def test_archive_playlist_with_suffix_still_deletes_managed_playlist_row(
    db_with_phase6, fake_plex_module
):
    """The ManagedPlaylist row MUST be deleted regardless of suffix kwarg —
    archive semantics are unchanged.
    """
    pl = FakePlaylist("730", "Composer · ToArchive", [])
    fake_plex_module._playlists = {"730": pl}

    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="730",
            composer_name="Composer · ToArchive",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import archive_playlist

    await archive_playlist(
        plex_url="http://plex.local",
        plex_token="token-X",
        playlist_rating_key="730",
        current_name="Composer · ToArchive",
        suffix="(archived 2026-05-12)",
    )

    from app.database import get_engine
    with Session(get_engine()) as fresh:
        row = fresh.exec(
            select(ManagedPlaylist).where(ManagedPlaylist.plex_rating_key == "730")
        ).first()
        assert row is None


@pytest.mark.asyncio
async def test_archive_playlist_token_sanitization_preserved(db_with_phase6, fake_plex_module):
    """T-06-02-03: error messages must redact the Plex token. Regression guard
    so the suffix-kwarg extension does not regress the existing _sanitize path.
    """
    pl = FakePlaylist("740", "Composer · SanitizeMe", [])
    fake_plex_module._playlists = {"740": pl}

    # Make editTitle raise an exception whose str() contains the token.
    token = "super-secret-token-XYZ"

    def _boom(_new_title):
        raise RuntimeError(f"plex error involving token={token}")

    pl.editTitle = _boom

    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="740",
            composer_name="Composer · SanitizeMe",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import archive_playlist

    with pytest.raises(RuntimeError) as exc_info:
        await archive_playlist(
            plex_url="http://plex.local",
            plex_token=token,
            playlist_rating_key="740",
            current_name="Composer · SanitizeMe",
            suffix="(archived 2026-05-12)",
        )
    msg = str(exc_info.value)
    assert token not in msg, f"Token leaked in exception: {msg}"
    assert "[REDACTED]" in msg


@pytest.mark.asyncio
async def test_archive_playlist_signature_accepts_kwarg_at_position_5(
    db_with_phase6, fake_plex_module
):
    """The function signature MUST accept `suffix` as positional-or-keyword
    so the Phase 6.1 migration's 4-arg call AND Plan 02's keyword-arg call
    both compile.
    """
    import inspect

    from app.services.plex_playlist_service import archive_playlist

    sig = inspect.signature(archive_playlist)
    params = list(sig.parameters.values())
    # 5 params: plex_url, plex_token, playlist_rating_key, current_name, suffix
    assert len(params) == 5, (
        f"archive_playlist must have exactly 5 parameters (4 existing + suffix); "
        f"got {len(params)}: {[p.name for p in params]}"
    )
    suffix_param = params[4]
    assert suffix_param.name == "suffix"
    # Must be POSITIONAL_OR_KEYWORD (not KEYWORD_ONLY) so existing 4-arg callers
    # remain valid (they don't pass suffix at all, defaulting to "(archived)").
    assert suffix_param.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD, (
        f"suffix must be POSITIONAL_OR_KEYWORD; got {suffix_param.kind}"
    )
    assert suffix_param.default == "(archived)", (
        f"suffix default must be '(archived)' for Phase 6.1 migration "
        f"back-compat; got {suffix_param.default!r}"
    )

    # Sanity check: the function works when called with no suffix (4-arg form).
    pl = FakePlaylist("750", "Composer · SignatureCheck", [])
    fake_plex_module._playlists = {"750": pl}
    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="750",
            composer_name="Composer · SignatureCheck",
        )
    )
    db_with_phase6.commit()
    await archive_playlist(
        "http://plex.local", "token-X", "750", "Composer · SignatureCheck",
    )
    assert pl.edit_title_calls == ["Composer · SignatureCheck (archived)"]


# ---------------------------------------------------------------------------
# Test 9: rename_playlist validates Composer · prefix
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_rename_playlist_validates_composer_prefix(db_with_phase6, fake_plex_module):
    pl = FakePlaylist("800", "Composer · Old", [])
    fake_plex_module._playlists = {"800": pl}

    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="800",
            composer_name="Composer · Old",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import rename_playlist

    with pytest.raises(ValueError, match="Composer · "):
        await rename_playlist(
            plex_url="http://plex.local",
            plex_token="token-X",
            playlist_rating_key="800",
            new_name="My Renamed Playlist",
        )

    # Valid prefix → succeeds + updates ManagedPlaylist.composer_name.
    await rename_playlist(
        plex_url="http://plex.local",
        plex_token="token-X",
        playlist_rating_key="800",
        new_name="Composer · Renamed",
    )
    assert "Composer · Renamed" in pl.edit_title_calls

    from app.database import get_engine
    with Session(get_engine()) as fresh:
        row = fresh.exec(
            select(ManagedPlaylist).where(ManagedPlaylist.plex_rating_key == "800")
        ).first()
        assert row is not None
        assert row.composer_name == "Composer · Renamed"


# ---------------------------------------------------------------------------
# Regression: update_playlist_items MUST pass int (not bare str) to fetchItem
# ---------------------------------------------------------------------------
#
# PlexAPI 4.18.1's `PlexServer.fetchItem(ekey)` does naive URL concatenation
# when ekey is a bare string without a leading `/`, producing broken URLs like
# `http://host:32400` + `'77830'` → `http://host:3240077830` → InvalidURL.
# With an int, PlexAPI builds the canonical `/library/metadata/{int}` path.
#
# `ManagedPlaylist.plex_rating_key` is TEXT in SQLite, so naive callers pass
# the raw str → silent prod failure (caught at suggestions_service.py:853 by
# the broad except, logged as `update_playlist_items failed`, no further
# attempt). Discovered on 2026-05-16 NAS UAT after Phase 7.1's SQL refill mirror
# of the deleted Phase 7 LLM-ranking push branch went live; root-caused via
# the [PLEX-PUSH-DEBUG] instrumentation. See
# .planning/debug/plex-push-not-firing.md.
#
# The existing FakePlexServer.fetchItem accepts any arg (does `key = str(key)`
# on entry) — that's why the bug slipped through unit tests. This regression
# test uses a strict fake that rejects bare-string keys, mimicking PlexAPI's
# real behavior. If anyone ever drops the `int(...)` cast in
# plex_playlist_service.py:_get_current_keys or :_add_items, this test fails.

class StrictFakePlexServer(FakePlexServer):
    """Fake that rejects bare-string keys, mimicking PlexAPI URL concat behavior."""
    _fetchitem_arg_types: list = []

    def fetchItem(self, key):
        # Record the argument type for assertion.
        type(self)._fetchitem_arg_types.append(type(key).__name__)
        # Real PlexAPI 4.18.1 builds a broken URL for bare-string ekey lacking
        # a `/` prefix. Simulate by rejecting str inputs that aren't paths.
        if isinstance(key, str) and not key.startswith("/"):
            raise ValueError(
                f"StrictFakePlexServer.fetchItem: bare-string key {key!r} "
                "would trigger naive URL concat in real PlexAPI. "
                "Pass int or path-prefixed str."
            )
        # int → look up by str() in the existing maps (test convenience).
        lookup = str(key) if isinstance(key, int) else key
        if lookup in self._playlists:
            return self._playlists[lookup]
        if lookup in self._tracks:
            return self._tracks[lookup]
        raise KeyError(f"StrictFakePlexServer.fetchItem: unknown key {key!r}")


@pytest.fixture
def strict_fake_plex_module(monkeypatch):
    class _FreshStrict(StrictFakePlexServer):
        _playlists = {}
        _tracks = {}
        _create_returns_key = "999"
        _drop_keys_on_create = set()
        _drop_keys_on_addItems = set()
        _fetchitem_arg_types = []

    monkeypatch.setattr(
        "app.services.plex_playlist_service.PlexServer",
        _FreshStrict,
    )
    return _FreshStrict


@pytest.mark.asyncio
async def test_update_playlist_items_passes_int_to_fetchitem(
    db_with_phase6, strict_fake_plex_module
):
    """REGRESSION (2026-05-16 NAS UAT): every fetchItem call inside
    update_playlist_items MUST receive an int rating key. The strict fake
    raises ValueError on bare-string keys to mimic PlexAPI's naive URL concat.
    """
    strict_fake_plex_module._tracks = {
        k: FakeTrack(k) for k in ("1001", "1002", "1003", "1004", "1005")
    }
    pl = FakePlaylist(
        rating_key="500",
        title="Composer · Workout",
        items=[FakeTrack("1001"), FakeTrack("1002"), FakeTrack("1003")],
    )
    strict_fake_plex_module._playlists = {"500": pl}

    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(
        ManagedPlaylist(
            kind="vibe",
            plex_rating_key="500",
            composer_name="Composer · Workout",
        )
    )
    db_with_phase6.commit()

    from app.services.plex_playlist_service import update_playlist_items

    # Note: caller passes STRING rating keys (this is the production shape —
    # the values come from a TEXT column). The fix lives INSIDE
    # update_playlist_items, which must cast to int before fetchItem.
    result = await update_playlist_items(
        plex_url="http://plex.local",
        plex_token="token-X",
        playlist_rating_key="500",        # str, as production passes
        desired_rating_keys=["1002", "1004", "1005"],   # str, as production
    )

    # The strict fake would have raised ValueError if any fetchItem call got
    # a bare str. Reaching this point means all fetchItem calls received int.
    # Additionally assert it explicitly via the recorded arg types.
    assert strict_fake_plex_module._fetchitem_arg_types, \
        "Expected at least one fetchItem call; recorded zero."
    assert all(t == "int" for t in strict_fake_plex_module._fetchitem_arg_types), \
        f"Expected every fetchItem call to receive int; got {strict_fake_plex_module._fetchitem_arg_types}"

    # Sanity: additive push still works correctly.
    assert sorted(result.added) == ["1004", "1005"]
    assert "1002" in result.unchanged


# ===========================================================================
# Phase 7.1 follow-up — prune_suggestions_playlist_to_mirror tests
#
# Weekly Sun 03:00 UTC prune of the Composer · Suggestions Plex playlist
# down to the current SuggestionsMirror contents. Hard-asserts kind
# == 'suggestions' before any Plex mutation.
# ===========================================================================


@pytest.fixture
def db_with_suggestions(test_engine) -> Generator[Session, None, None]:
    """Fixture that creates the same tables as db_with_phase6 PLUS the Phase 7
    SuggestionsMirror table so the prune tests can seed mirror rows.
    """
    from app.models.settings import ServiceConfig  # noqa: F401
    from app.models.track import SyncState, Track  # noqa: F401
    from app.models.event_log import EventLog  # noqa: F401
    from app.models.llm_usage import LLMUsage  # noqa: F401
    from app.models.taste_profile import TasteProfile  # noqa: F401
    from app.models.vibe import (  # noqa: F401
        ManagedPlaylist,
        SetupState,
        TrackVibe,
        Vibe,
    )
    from app.models.suggestions import (  # noqa: F401
        NegativeSignal,
        RefillTriggerLog,
        SuggestionHistory,
        SuggestionsMirror,
    )

    SQLModel.metadata.create_all(test_engine)
    with Session(test_engine) as session:
        yield session
    SQLModel.metadata.drop_all(test_engine)


def _seed_track_and_mirror(session, *, track_id: int, plex_rating_key: str,
                            position: int) -> None:
    """Insert a Track + SuggestionsMirror row joined by track_id."""
    from app.models.track import Track
    from app.models.suggestions import SuggestionsMirror

    session.add(Track(
        id=track_id,
        plex_rating_key=plex_rating_key,
        title=f"Track {plex_rating_key}",
        artist=f"Artist {plex_rating_key}",
        album=f"Album {plex_rating_key}",
    ))
    session.flush()
    session.add(SuggestionsMirror(
        track_id=track_id,
        position=position,
        added_at="2026-05-16T03:00:00+00:00",
    ))


def _seed_suggestions_managed_playlist(session, *, plex_rating_key: str,
                                        kind: str = "suggestions") -> None:
    from app.models.vibe import ManagedPlaylist
    session.add(ManagedPlaylist(
        kind=kind,
        plex_rating_key=plex_rating_key,
        composer_name="Composer · Suggestions",
        track_count=0,
    ))


@pytest.mark.asyncio
async def test_prune_removes_played_and_rotated_out_tracks(
    db_with_suggestions, strict_fake_plex_module
):
    """Plex has [101, 102, 103, 104, 105]; mirror has [101, 102].

    After prune: Plex = [101, 102]; removeItems called with [103, 104, 105].
    Uses StrictFakePlexServer to lock in GAP-03 int-cast for the prune path.
    """
    strict_fake_plex_module._tracks = {
        k: FakeTrack(k) for k in ("101", "102", "103", "104", "105")
    }
    pl = FakePlaylist(
        rating_key="500",
        title="Composer · Suggestions",
        items=[FakeTrack(k) for k in ("101", "102", "103", "104", "105")],
    )
    strict_fake_plex_module._playlists = {"500": pl}

    _seed_suggestions_managed_playlist(
        db_with_suggestions, plex_rating_key="500",
    )
    _seed_track_and_mirror(
        db_with_suggestions, track_id=1, plex_rating_key="101", position=0,
    )
    _seed_track_and_mirror(
        db_with_suggestions, track_id=2, plex_rating_key="102", position=1,
    )
    # Tracks 103, 104, 105 exist in Track table but NOT in mirror — they
    # should be pruned from Plex.
    from app.models.track import Track
    db_with_suggestions.add(Track(
        id=3, plex_rating_key="103", title="t3", artist="a3", album="al3",
    ))
    db_with_suggestions.add(Track(
        id=4, plex_rating_key="104", title="t4", artist="a4", album="al4",
    ))
    db_with_suggestions.add(Track(
        id=5, plex_rating_key="105", title="t5", artist="a5", album="al5",
    ))
    db_with_suggestions.commit()

    from app.services.plex_playlist_service import (
        prune_suggestions_playlist_to_mirror,
    )

    result = await prune_suggestions_playlist_to_mirror(
        plex_url="http://plex.local",
        plex_token="token-X",
    )

    # removeItems was called exactly once with [103, 104, 105].
    assert len(pl.remove_calls) == 1, (
        f"Expected one removeItems call; got {len(pl.remove_calls)}"
    )
    removed_keys = sorted(t.ratingKey for t in pl.remove_calls[0])
    assert removed_keys == ["103", "104", "105"]

    # Plex playlist now contains only the mirror contents.
    final_keys = sorted(t.ratingKey for t in pl.items())
    assert final_keys == ["101", "102"]

    # Result shape correct.
    assert sorted(result.removed) == ["103", "104", "105"]
    assert result.still_present_after_remove == []
    assert result.mirror_size == 2
    assert result.final_plex_count == 2

    # GAP-03 invariant: every fetchItem call received int.
    assert strict_fake_plex_module._fetchitem_arg_types, (
        "Expected at least one fetchItem call"
    )
    assert all(
        t == "int"
        for t in strict_fake_plex_module._fetchitem_arg_types
    ), (
        f"Expected every fetchItem call to receive int; got "
        f"{strict_fake_plex_module._fetchitem_arg_types}"
    )


@pytest.mark.asyncio
async def test_prune_preserves_tracks_still_in_mirror(
    db_with_suggestions, fake_plex_module
):
    """Plex has [101, 102]; mirror has [101, 102, 103, 104].

    Plex is a SUBSET of mirror → to_remove is empty → no removeItems call,
    PruneResult.removed == [].
    """
    fake_plex_module._tracks = {
        k: FakeTrack(k) for k in ("101", "102", "103", "104")
    }
    pl = FakePlaylist(
        rating_key="600",
        title="Composer · Suggestions",
        items=[FakeTrack("101"), FakeTrack("102")],
    )
    fake_plex_module._playlists = {"600": pl}

    _seed_suggestions_managed_playlist(
        db_with_suggestions, plex_rating_key="600",
    )
    for tid, rk in [(1, "101"), (2, "102"), (3, "103"), (4, "104")]:
        _seed_track_and_mirror(
            db_with_suggestions, track_id=tid, plex_rating_key=rk,
            position=tid - 1,
        )
    db_with_suggestions.commit()

    from app.services.plex_playlist_service import (
        prune_suggestions_playlist_to_mirror,
    )

    result = await prune_suggestions_playlist_to_mirror(
        plex_url="http://plex.local",
        plex_token="token-X",
    )

    # NO removeItems call at all.
    assert len(pl.remove_calls) == 0
    # Plex unchanged.
    assert sorted(t.ratingKey for t in pl.items()) == ["101", "102"]
    # Result shape.
    assert result.removed == []
    assert result.still_present_after_remove == []
    assert result.mirror_size == 4
    assert result.final_plex_count == 2


@pytest.mark.asyncio
async def test_prune_raises_if_kind_is_not_suggestions(
    db_with_suggestions, fake_plex_module, monkeypatch
):
    """Hard-assert: if ManagedPlaylist.kind != 'suggestions', raise
    PermissionError BEFORE any Plex call.

    Belt-and-suspenders: the SELECT filter alone should already prevent
    this case, but we monkeypatch _find_suggestions_managed_playlist_sync
    to return a kind='vibe' row, simulating a future miswiring of the
    SELECT. The hard-assert must fire.
    """
    # No playlists / tracks registered on the fake — the test should not
    # reach any Plex call.
    fake_plex_module._tracks = {}
    fake_plex_module._playlists = {}

    from app.models.vibe import ManagedPlaylist
    from app.services import plex_playlist_service as pps

    # Build a kind='vibe' row (not committed — passed via monkeypatched
    # helper) so the assertion path is hit.
    spoofed_row = ManagedPlaylist(
        kind="vibe",
        plex_rating_key="500",
        composer_name="Composer · Vibe Workout",
        track_count=0,
    )

    def _spoofed_finder():
        return spoofed_row

    monkeypatch.setattr(
        pps,
        "_find_suggestions_managed_playlist_sync",
        _spoofed_finder,
    )

    with pytest.raises(PermissionError, match="kind"):
        await pps.prune_suggestions_playlist_to_mirror(
            plex_url="http://plex.local",
            plex_token="token-X",
        )


@pytest.mark.asyncio
async def test_prune_is_no_op_when_plex_subset_of_mirror(
    db_with_suggestions, fake_plex_module
):
    """Plex has [101]; mirror has [101, 102, 103, 104, 105].

    Plex IS a strict subset of mirror → to_remove empty → PruneResult.removed
    == [] and zero removeItems calls.
    """
    fake_plex_module._tracks = {
        k: FakeTrack(k) for k in ("101", "102", "103", "104", "105")
    }
    pl = FakePlaylist(
        rating_key="700",
        title="Composer · Suggestions",
        items=[FakeTrack("101")],
    )
    fake_plex_module._playlists = {"700": pl}

    _seed_suggestions_managed_playlist(
        db_with_suggestions, plex_rating_key="700",
    )
    for tid, rk in [(1, "101"), (2, "102"), (3, "103"), (4, "104"), (5, "105")]:
        _seed_track_and_mirror(
            db_with_suggestions, track_id=tid, plex_rating_key=rk,
            position=tid - 1,
        )
    db_with_suggestions.commit()

    from app.services.plex_playlist_service import (
        prune_suggestions_playlist_to_mirror,
    )

    result = await prune_suggestions_playlist_to_mirror(
        plex_url="http://plex.local",
        plex_token="token-X",
    )

    assert pl.remove_calls == []
    assert result.removed == []
    assert sorted(t.ratingKey for t in pl.items()) == ["101"]
    assert result.mirror_size == 5
    assert result.final_plex_count == 1


# ---------------------------------------------------------------------------
# 260517-l84 — self-heal when user deletes the Composer · Suggestions Plex
# playlist out from under us. Mirrors the same heal pattern shipped in
# suggestions_service.refill_mirror_sql (commit 719c6b7).
#
# INVARIANTS pinned by these tests (do NOT regress in future refactors):
#   1. NotFound detection runs BEFORE _sanitize/raise (sanitize mangles
#      type(exc) so the predicate would never match downstream).
#   2. _materialize_suggestions_plex_playlist is lazy-imported INSIDE the
#      function body (avoid circular import with suggestions_service).
#   3. The heal branch calls materialize with sorted(mirror_keys) positionally.
#   4. Empty-mirror case still calls materialize (with []) so the function
#      contract — "materialize is the single heal entry point" — stays clean;
#      materialize itself early-returns None per suggestions_service.py:266.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prune_self_heals_when_plex_playlist_vanished(
    db_with_suggestions, fake_plex_module, monkeypatch
):
    """User deleted the Composer · Suggestions Plex playlist (e.g., via
    Plexamp). The Sunday 03:00 UTC weekly tick MUST self-heal by
    re-materializing the playlist from current SuggestionsMirror contents
    instead of raising NotFound (which would leave the user stranded
    forever — stale plex_rating_key referencing a deleted playlist).
    """
    # Register the 3 mirror tracks on the fake so the heal-branch
    # materialize call could plausibly fetch them — although we
    # monkeypatch materialize itself below, so they're never actually
    # fetched on the heal path.
    fake_plex_module._tracks = {
        k: FakeTrack(k) for k in ("101", "102", "103")
    }
    # CRITICAL: do NOT register playlist key "999" in _playlists — the
    # fetchItem call inside _get_current_keys must raise. Override the
    # default KeyError behavior with a proper plexapi NotFound (the
    # production heal predicate matches on `isinstance(exc, NotFound)`).
    original_fetch_item = fake_plex_module.fetchItem

    def _fetch_or_404(self, key):
        if str(key) == "999":
            from plexapi import exceptions as _plexex
            raise _plexex.NotFound(
                "(404) not_found; <html>Plex error page</html>"
            )
        return original_fetch_item(self, key)

    monkeypatch.setattr(fake_plex_module, "fetchItem", _fetch_or_404)

    _seed_suggestions_managed_playlist(
        db_with_suggestions, plex_rating_key="999",
    )
    for tid, rk in [(1, "101"), (2, "102"), (3, "103")]:
        _seed_track_and_mirror(
            db_with_suggestions, track_id=tid, plex_rating_key=rk,
            position=tid - 1,
        )
    db_with_suggestions.commit()

    # Monkeypatch the heal entry point — captures the call args so we can
    # verify the heal branch fires with the right shape.
    from unittest.mock import AsyncMock
    materialize_mock = AsyncMock(return_value="9001")
    monkeypatch.setattr(
        "app.services.suggestions_service._materialize_suggestions_plex_playlist",
        materialize_mock,
    )

    from app.services.plex_playlist_service import (
        prune_suggestions_playlist_to_mirror,
    )

    # MUST NOT raise — heal branch turns NotFound into a successful return.
    result = await prune_suggestions_playlist_to_mirror(
        plex_url="http://plex.local",
        plex_token="token-X",
    )

    # Heal branch entered exactly once.
    assert materialize_mock.await_count == 1, (
        f"Expected materialize called exactly once; got "
        f"{materialize_mock.await_count}"
    )
    # Production passes (plex_url, plex_token, sorted_mirror) positionally.
    assert materialize_mock.await_args.args == (
        "http://plex.local",
        "token-X",
        ["101", "102", "103"],
    ), (
        f"Expected positional args (plex_url, plex_token, sorted(mirror)); "
        f"got args={materialize_mock.await_args.args}, "
        f"kwargs={materialize_mock.await_args.kwargs}"
    )

    # Result shape: heal path returns mirror-count for both mirror_size
    # and final_plex_count (newly materialized playlist seeded with the
    # full mirror — Gotcha #3 in the locked design).
    assert result.removed == []
    assert result.still_present_after_remove == []
    assert result.mirror_size == 3
    assert result.final_plex_count == 3


@pytest.mark.asyncio
async def test_prune_self_heals_empty_mirror_returns_zero_count(
    db_with_suggestions, fake_plex_module, monkeypatch, caplog
):
    """Edge case: Plex playlist vanished AND SuggestionsMirror is empty.

    The heal branch still calls materialize (with []) so the function
    contract stays clean — materialize itself early-returns None per
    suggestions_service.py:266 (empty seed_rating_keys). The function
    returns PruneResult(mirror_size=0, final_plex_count=0) and logs at
    INFO that materialize was a no-op.
    """
    fake_plex_module._tracks = {}

    original_fetch_item = fake_plex_module.fetchItem

    def _fetch_or_404(self, key):
        if str(key) == "999":
            from plexapi import exceptions as _plexex
            raise _plexex.NotFound(
                "(404) not_found; <html>Plex error page</html>"
            )
        return original_fetch_item(self, key)

    monkeypatch.setattr(fake_plex_module, "fetchItem", _fetch_or_404)

    _seed_suggestions_managed_playlist(
        db_with_suggestions, plex_rating_key="999",
    )
    # NO mirror rows seeded — empty mirror edge case.
    db_with_suggestions.commit()

    from unittest.mock import AsyncMock
    materialize_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "app.services.suggestions_service._materialize_suggestions_plex_playlist",
        materialize_mock,
    )

    import logging
    caplog.set_level(logging.INFO, logger="app.services.plex_playlist_service")

    from app.services.plex_playlist_service import (
        prune_suggestions_playlist_to_mirror,
    )

    result = await prune_suggestions_playlist_to_mirror(
        plex_url="http://plex.local",
        plex_token="token-X",
    )

    # Heal-branch materialize was called with empty list (sorted([]) == []).
    assert materialize_mock.await_count == 1
    assert materialize_mock.await_args.args == (
        "http://plex.local",
        "token-X",
        [],
    )

    # Zero-count result (the new playlist would have 0 tracks).
    assert result.removed == []
    assert result.still_present_after_remove == []
    assert result.mirror_size == 0
    assert result.final_plex_count == 0

    # The INFO log explains the empty-mirror path was hit.
    assert any("mirror is empty" in rec.message for rec in caplog.records), (
        f"Expected 'mirror is empty' INFO log; got "
        f"{[r.message for r in caplog.records]}"
    )


@pytest.mark.asyncio
async def test_prune_succeeds_when_track_vanished_from_library(
    db_with_suggestions, strict_fake_plex_module
):
    """261128-ee3 REGRESSION — NAS: prune silently stopped removing anything.

    A track still sitting on the Plex playlist but gone from the library
    (Lidarr upgrade / re-import / delete) made the old per-track
    ``plex.fetchItem(int(k))`` raise, aborting the WHOLE removal every week.
    Here 104 is on the playlist but NOT in the server's library map, so any
    library lookup for it would raise KeyError. Prune must still remove all
    three non-mirror tracks.
    """
    strict_fake_plex_module._tracks = {
        k: FakeTrack(k) for k in ("101", "103", "105")  # 104 vanished
    }
    pl = FakePlaylist(
        rating_key="500",
        title="Composer · Suggestions",
        items=[FakeTrack(k) for k in ("101", "103", "104", "105")],
    )
    strict_fake_plex_module._playlists = {"500": pl}

    _seed_suggestions_managed_playlist(
        db_with_suggestions, plex_rating_key="500",
    )
    _seed_track_and_mirror(
        db_with_suggestions, track_id=1, plex_rating_key="101", position=0,
    )
    db_with_suggestions.commit()

    from app.services.plex_playlist_service import (
        prune_suggestions_playlist_to_mirror,
    )

    result = await prune_suggestions_playlist_to_mirror(
        plex_url="http://plex.local", plex_token="token-X",
    )

    assert sorted(result.removed) == ["103", "104", "105"]
    assert result.still_present_after_remove == []
    assert [t.ratingKey for t in pl.items()] == ["101"]


@pytest.mark.asyncio
async def test_update_playlist_items_skips_track_missing_from_plex(
    db_with_phase6, monkeypatch,
):
    """261128-ee3 — a stale track key must not fail the whole push (that
    404 was misread as 'playlist deleted' → duplicate playlists)."""
    from plexapi.exceptions import NotFound

    pl = FakePlaylist(rating_key="500", title="Composer · Suggestions",
                      items=[FakeTrack("1")])

    class _Server(FakePlexServer):
        _playlists = {"500": pl}
        _tracks = {"2": FakeTrack("2")}

        def fetchItem(self, key):
            key = str(key)
            if key in self._playlists:
                return self._playlists[key]
            if key in self._tracks:
                return self._tracks[key]
            raise NotFound(f"{key} not found")

    monkeypatch.setattr(
        "app.services.plex_playlist_service.PlexServer", _Server,
    )
    from app.models.vibe import ManagedPlaylist
    db_with_phase6.add(ManagedPlaylist(
        kind="suggestions", plex_rating_key="500",
        composer_name="Composer · Suggestions",
    ))
    db_with_phase6.commit()

    from app.services.plex_playlist_service import update_playlist_items

    result = await update_playlist_items(
        "http://plex", "tok", "500", ["1", "2", "3"],
    )
    assert sorted(t.ratingKey for t in pl.items()) == ["1", "2"]
    assert result.silently_dropped == ["3"]
