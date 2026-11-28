from __future__ import annotations

from sqlmodel import SQLModel, text


def test_init_db_creates_tables(test_engine):
    """init_db creates the ServiceConfig table."""
    from app.models.settings import ServiceConfig  # noqa: F401

    SQLModel.metadata.create_all(test_engine)

    with test_engine.connect() as conn:
        result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
        tables = [row[0] for row in result]

    assert "serviceconfig" in tables


def test_wal_mode_active(test_engine):
    """SQLite WAL mode is active after engine connection."""
    with test_engine.connect() as conn:
        result = conn.execute(text("PRAGMA journal_mode"))
        mode = result.scalar()

    assert mode == "wal"


def test_foreign_keys_enabled(test_engine):
    """SQLite foreign keys are enabled after engine connection."""
    with test_engine.connect() as conn:
        result = conn.execute(text("PRAGMA foreign_keys"))
        fk = result.scalar()

    assert fk == 1


def test_busy_timeout_pragma_is_set_to_30000():
    """Quick 260528-jlg set busy_timeout=5000; 261128-ee3 raised it to 30s
    because the Sunday tick still lost lock races against the library
    sync's per-batch write transactions on the NAS.

    Uses the PRODUCTION engine (app.database.get_engine, pointed at a tmp
    DB by the autouse conftest fixture) — the ``test_engine`` fixture has
    its own pragma listener and reports sqlite3's built-in 5000ms default,
    which is how the original 5000 assertion passed without testing
    anything."""
    from app.database import get_engine

    with get_engine().connect() as conn:
        result = conn.execute(text("PRAGMA busy_timeout"))
        timeout_ms = result.scalar()

    assert timeout_ms == 30000


def test_phase5_migration(test_engine):
    """OPS-01: init_db() creates Phase 5 schema additions.

    Asserts:
    - 4 new Track columns: user_rating, last_viewed_at, view_count, rating_changed_at
    - 3 new tables: eventlog, llmusage, tasteprofile
    - 1 new index: ix_track_user_rating (RATE-04)
    """
    import sqlite3

    from app.database import init_db

    init_db()

    db_path = str(test_engine.url).replace("sqlite:///", "")
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    try:
        cur.execute("PRAGMA table_info(track)")
        cols = {row[1]: row[2] for row in cur.fetchall()}
        # SQLite type affinity: REAL == FLOAT (both fall in NUMERIC/REAL affinity).
        # SQLAlchemy/SQLModel emits FLOAT when create_all() runs first; ALTER emits REAL.
        # Either is acceptable per Phase 5 D-15 (Plan accepts both).
        assert cols.get("user_rating", "").upper() in ("REAL", "FLOAT"), (
            f"user_rating column type wrong: {cols.get('user_rating')!r}"
        )
        assert cols.get("last_viewed_at", "").upper() in ("TEXT", "VARCHAR")
        # SQLite reports declared type; INTEGER affinity covers int/bigint/smallint.
        assert cols.get("view_count", "").upper().startswith("INTEGER")
        assert cols.get("rating_changed_at", "").upper() in ("TEXT", "VARCHAR")

        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cur.fetchall()}
        assert {"eventlog", "llmusage", "tasteprofile"}.issubset(tables), (
            f"Missing Phase 5 tables. Found: {tables}"
        )

        cur.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='ix_track_user_rating'"
        )
        assert cur.fetchone() is not None, "ix_track_user_rating index not created"
    finally:
        conn.close()
