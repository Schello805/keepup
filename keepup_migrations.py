from __future__ import annotations

import sqlite3
from collections.abc import Callable


Migration = Callable[[sqlite3.Cursor], None]


def _baseline(_cursor: sqlite3.Cursor) -> None:
    """Record the schema that predates explicit migrations."""


def _daily_check_counts(cursor: sqlite3.Cursor) -> None:
    """Keep retained check counts in sync with inserts, imports and retention."""
    cursor.execute("""
        CREATE TABLE check_counts_daily (
            monitor_id INTEGER NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
            day TEXT NOT NULL,
            checks INTEGER NOT NULL,
            successes INTEGER NOT NULL,
            PRIMARY KEY (monitor_id, day)
        ) WITHOUT ROWID
    """)
    cursor.execute("""
        INSERT INTO check_counts_daily (monitor_id, day, checks, successes)
        SELECT monitor_id, substr(checked_at, 1, 10), COUNT(*), SUM(status = 'up')
        FROM checks
        GROUP BY monitor_id, substr(checked_at, 1, 10)
    """)
    add = """
        INSERT INTO check_counts_daily (monitor_id, day, checks, successes)
        VALUES (NEW.monitor_id, substr(NEW.checked_at, 1, 10), 1, NEW.status = 'up')
        ON CONFLICT(monitor_id, day) DO UPDATE SET
            checks = checks + 1, successes = successes + excluded.successes;
    """
    remove = """
        UPDATE check_counts_daily
        SET checks = checks - 1, successes = successes - (OLD.status = 'up')
        WHERE monitor_id = OLD.monitor_id AND day = substr(OLD.checked_at, 1, 10);
        DELETE FROM check_counts_daily
        WHERE monitor_id = OLD.monitor_id AND day = substr(OLD.checked_at, 1, 10) AND checks = 0;
    """
    cursor.execute(f"CREATE TRIGGER count_check AFTER INSERT ON checks BEGIN {add} END")
    cursor.execute(f"CREATE TRIGGER uncount_check AFTER DELETE ON checks BEGIN {remove} END")
    cursor.execute(f"""
        CREATE TRIGGER recount_check AFTER UPDATE OF monitor_id, checked_at, status ON checks
        BEGIN {remove} {add} END
    """)


def _monitor_dependencies_and_tcp(cursor: sqlite3.Cursor) -> None:
    # SQLite cannot widen a column CHECK in place. Keep IDs, all existing
    # columns and the AUTOINCREMENT high-water mark, including deleted IDs.
    schema = cursor.execute("SELECT sql FROM sqlite_master WHERE name = 'monitors'").fetchone()[0]
    old_check = "CHECK(type IN ('http', 'ping'))"
    if old_check in schema:
        sequence = cursor.execute("SELECT seq FROM sqlite_sequence WHERE name = 'monitors'").fetchone()
        new_schema = schema[schema.index("("):].replace(old_check, "CHECK(type IN ('http', 'ping', 'tcp'))")
        cursor.execute("CREATE TABLE monitors_new " + new_schema)
        cursor.execute("INSERT INTO monitors_new SELECT * FROM monitors")
        cursor.execute("DROP TABLE monitors")
        cursor.execute("ALTER TABLE monitors_new RENAME TO monitors")
        if sequence:
            cursor.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'monitors'", (sequence[0],))
    cursor.execute("ALTER TABLE monitors ADD COLUMN parent_id INTEGER REFERENCES monitors(id) ON DELETE SET NULL")
    cursor.execute("ALTER TABLE monitors ADD COLUMN alert_deferred INTEGER NOT NULL DEFAULT 0")
    cursor.execute("CREATE INDEX idx_monitors_parent ON monitors(parent_id)")
    if cursor.execute("PRAGMA foreign_key_check").fetchone():
        raise sqlite3.IntegrityError("Ungültige Verknüpfungen nach der Monitor-Migration.")


MIGRATIONS: tuple[tuple[int, Migration], ...] = (
    (1, _baseline),
    (2, _daily_check_counts),
    (3, _monitor_dependencies_and_tcp),
)
CURRENT_SCHEMA_VERSION = MIGRATIONS[-1][0]


def apply_schema_migrations(cursor: sqlite3.Cursor, applied_at: str) -> int:
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    row = cursor.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
    current = int(row["version"] or 0) if row else 0
    for version, migration in MIGRATIONS:
        if version <= current:
            continue
        migration(cursor)
        cursor.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, applied_at),
        )
        current = version
    return current
