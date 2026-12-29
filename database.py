from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from keepup_migrations import CURRENT_SCHEMA_VERSION, apply_schema_migrations
from keepup_formatting import format_bytes_compact
from keepup_targets import parse_tcp_target


logger = logging.getLogger("keepup.database")
BASE_DIR = Path(__file__).resolve().parent
DATABASE_URL = BASE_DIR / "keepup.db"
HISTORY_LIMIT = 30
BACKUP_HISTORY_HOURS = 24
SECRET_SETTING_KEYS = {"telegram_bot_token", "smtp_password", "ntfy_token", "ntfy_password"}
_database_metrics_cache: dict[str, Any] = {"key": None, "expires_at": 0.0, "value": None}

DEFAULT_SETTINGS = {
    "app_name": "KeepUp",
    "refresh_interval": 10,
    "keepup_base_url": "",
    "app_timezone": "UTC",
    "weather_location": "",
    "default_monitor_interval": 60,
    "global_monitor_interval_override": 0,
    "down_failures_threshold": 3,
    "up_successes_threshold": 1,
    "retention_days": 7,
    "flapping_window_minutes": 15,
    "flapping_transition_threshold": 3,
    "notification_batch_window_seconds": 30,
    "scheduler_jitter_seconds": 10,
    "telegram_enabled": False,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "ntfy_enabled": False,
    "ntfy_server_url": "",
    "ntfy_topic": "",
    "ntfy_token": "",
    "ntfy_username": "",
    "ntfy_password": "",
    "ntfy_priority": 3,
    "smtp_enabled": False,
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_username": "",
    "smtp_password": "",
    "smtp_from_email": "",
    "smtp_to_email": "",
    "smtp_use_tls": True,
    "smtp_use_ssl": False,
}


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _backup_history_cutoff() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=BACKUP_HISTORY_HOURS)


def _is_within_backup_history(timestamp: Optional[str], cutoff: datetime) -> bool:
    parsed = _parse_iso(timestamp)
    # Keep malformed legacy timestamps instead of silently discarding data.
    return parsed is None or parsed >= cutoff


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _format_duration_seconds(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    seconds = max(0, int(round(seconds)))
    mins, sec = divmod(seconds, 60)
    hrs, mins = divmod(mins, 60)
    days, hrs = divmod(hrs, 24)
    if days:
        return f"{days}d {hrs}h"
    if hrs:
        return f"{hrs}h {mins}m"
    if mins:
        return f"{mins}m"
    return f"{sec}s"


def _compute_sla_window(
    cursor: sqlite3.Cursor,
    monitor_id: int,
    window_days: int,
    now: datetime,
) -> dict[str, Any]:
    window_days = max(1, int(window_days))
    window_start = now - timedelta(days=window_days)
    window_seconds = (now - window_start).total_seconds()

    cursor.execute(
        """
        SELECT started_at, ended_at
        FROM incidents
        WHERE monitor_id = ?
          AND started_at <= ?
          AND (ended_at IS NULL OR ended_at >= ?)
        ORDER BY started_at ASC, id ASC
        """,
        (monitor_id, now.isoformat(), window_start.isoformat()),
    )
    incidents = cursor.fetchall()

    downtime_seconds = 0.0
    incident_count = 0
    mttr_durations: list[float] = []

    for row in incidents:
        started = _parse_iso(row["started_at"]) or window_start
        ended = _parse_iso(row["ended_at"]) or now

        overlap_start = max(started, window_start)
        overlap_end = min(ended, now)
        if overlap_end <= overlap_start:
            continue

        incident_count += 1
        downtime_seconds += (overlap_end - overlap_start).total_seconds()

        if row["ended_at"] is not None:
            mttr_durations.append((ended - started).total_seconds())

    downtime_seconds = min(downtime_seconds, window_seconds)
    uptime_ratio = 1.0 if window_seconds <= 0 else max(0.0, (window_seconds - downtime_seconds) / window_seconds)
    uptime_pct = round(uptime_ratio * 100.0, 3)
    mttr_seconds = (sum(mttr_durations) / len(mttr_durations)) if mttr_durations else None

    return {
        "window_days": window_days,
        "uptime_pct": uptime_pct,
        "incident_count": incident_count,
        "downtime_seconds": int(round(downtime_seconds)),
        "downtime_human": _format_duration_seconds(downtime_seconds),
        "mttr_seconds": int(round(mttr_seconds)) if mttr_seconds is not None else None,
        "mttr_human": _format_duration_seconds(mttr_seconds),
    }


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DATABASE_URL, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db() -> None:
    with closing(get_db()) as conn:
        # Journal mode is persistent and may require an exclusive lock. Set it once
        # during startup instead of blocking every web request and monitor check.
        conn.execute("PRAGMA journal_mode = WAL")
        try:
            auto_vac = conn.execute("PRAGMA auto_vacuum").fetchone()
            if auto_vac and int(auto_vac[0]) == 0:
                conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                conn.execute("VACUUM")
        except sqlite3.OperationalError:
            pass
        cursor = conn.cursor()
        cursor.executescript(
            """
            CREATE TABLE IF NOT EXISTS monitors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                type TEXT NOT NULL CHECK(type IN ('http', 'ping')),
                target TEXT NOT NULL,
                http_method TEXT NOT NULL DEFAULT 'GET',
                retry_count INTEGER NOT NULL DEFAULT 2,
                interval INTEGER NOT NULL DEFAULT 60,
                timeout INTEGER NOT NULL DEFAULT 10,
                enabled INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'unknown',
                last_error TEXT,
                last_response_time REAL,
                last_checked_at TEXT,
                last_change_at TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                consecutive_successes INTEGER NOT NULL DEFAULT 0,
                expected_text TEXT,
                forbidden_text TEXT,
                last_error_category TEXT,
                is_flapping INTEGER NOT NULL DEFAULT 0,
                flapping_until TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                monitor_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                response_time REAL,
                error_msg TEXT,
                error_category TEXT,
                checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (monitor_id) REFERENCES monitors(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS monitor_categories (
                monitor_id INTEGER NOT NULL,
                category TEXT NOT NULL COLLATE NOCASE,
                position INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (monitor_id, category),
                FOREIGN KEY (monitor_id) REFERENCES monitors(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                monitor_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                start_check_id INTEGER,
                end_check_id INTEGER,
                start_error_msg TEXT,
                end_error_msg TEXT,
                first_failed_at TEXT,
                confirmed_down_at TEXT,
                first_recovered_at TEXT,
                confirmed_up_at TEXT,
                confirmation_attempts INTEGER,
                recovery_attempts INTEGER,
                start_error_category TEXT,
                end_error_category TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (monitor_id) REFERENCES monitors(id) ON DELETE CASCADE,
                FOREIGN KEY (start_check_id) REFERENCES checks(id) ON DELETE SET NULL,
                FOREIGN KEY (end_check_id) REFERENCES checks(id) ON DELETE SET NULL
            );

            CREATE INDEX IF NOT EXISTS idx_checks_monitor_checked
            ON checks (monitor_id, checked_at DESC, id DESC);

            CREATE INDEX IF NOT EXISTS idx_checks_monitor_status_checked
            ON checks (monitor_id, status, checked_at DESC, id DESC);

            CREATE INDEX IF NOT EXISTS idx_incidents_monitor_started
            ON incidents (monitor_id, started_at DESC, ended_at);

            CREATE INDEX IF NOT EXISTS idx_incidents_start_check
            ON incidents (start_check_id);

            CREATE INDEX IF NOT EXISTS idx_incidents_end_check
            ON incidents (end_check_id);

            CREATE INDEX IF NOT EXISTS idx_monitor_categories_category
            ON monitor_categories (category COLLATE NOCASE, monitor_id);
            """
        )

        # Migration 3 rebuilds monitors. Disable cascading deletes only on this
        # initialization connection, before starting the atomic migration.
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        _ensure_monitor_columns(cursor)
        _ensure_check_columns(cursor)
        _ensure_incident_columns(cursor)
        cursor.execute(
            """
            INSERT OR IGNORE INTO monitor_categories (monitor_id, category, position)
            SELECT id, TRIM(category), 0
            FROM monitors
            WHERE TRIM(COALESCE(category, '')) != ''
            """
        )
        _seed_default_settings(cursor)
        apply_schema_migrations(cursor, utc_now())
        conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")


def get_database_metrics(cache_seconds: int = 30) -> dict[str, Any]:
    """Return cheap SQLite health metrics without scanning application tables."""
    now = time.monotonic()
    cache_key = str(DATABASE_URL)
    cached_value = _database_metrics_cache.get("value")
    if (
        _database_metrics_cache.get("key") == cache_key
        and now < float(_database_metrics_cache.get("expires_at") or 0.0)
        and isinstance(cached_value, dict)
    ):
        return dict(cached_value)

    wal_path = Path(f"{DATABASE_URL}-wal")
    metrics: dict[str, Any] = {
        "ok": False,
        "engine": f"SQLite {sqlite3.sqlite_version}",
        "database_size": format_bytes_compact(DATABASE_URL.stat().st_size if DATABASE_URL.exists() else 0),
        "wal_size": format_bytes_compact(wal_path.stat().st_size if wal_path.exists() else 0),
        "active_size": "-",
        "reusable_size": "-",
        "reusable_percent": None,
        "response_time_ms": None,
        "disk_free": "-",
        "disk_used_percent": None,
        "retention_days": int(DEFAULT_SETTINGS["retention_days"]),
        "journal_mode": "-",
    }
    try:
        query_started_at = time.perf_counter()
        with closing(get_db()) as conn:
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
            free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).upper()
            retention_row = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                ("retention_days",),
            ).fetchone()
        response_time_ms = (time.perf_counter() - query_started_at) * 1000
        allocated_bytes = page_size * page_count
        reusable_bytes = page_size * free_pages
        active_bytes = max(0, allocated_bytes - reusable_bytes)
        disk_usage = shutil.disk_usage(DATABASE_URL.parent)
        if retention_row:
            metrics["retention_days"] = max(1, int(retention_row[0]))
        metrics.update(
            ok=True,
            active_size=format_bytes_compact(active_bytes),
            reusable_size=format_bytes_compact(reusable_bytes),
            reusable_percent=round((reusable_bytes / allocated_bytes) * 100, 1) if allocated_bytes else 0.0,
            response_time_ms=round(response_time_ms, 1),
            disk_free=format_bytes_compact(disk_usage.free),
            disk_used_percent=round((disk_usage.used / disk_usage.total) * 100, 1) if disk_usage.total else None,
            journal_mode=journal_mode,
        )
    except Exception as exc:
        logger.warning("database_metrics_failed error=%s", exc)

    _database_metrics_cache.update(key=cache_key, expires_at=now + max(1, cache_seconds), value=dict(metrics))
    return metrics


def get_schema_version() -> int:
    with closing(get_db()) as conn:
        row = conn.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
        return int(row["version"] or 0) if row else 0


def _ensure_monitor_columns(cursor: sqlite3.Cursor) -> None:
    cursor.execute("PRAGMA table_info(monitors)")
    existing_columns = {row["name"] for row in cursor.fetchall()}
    required_columns = {
        "http_method": "TEXT NOT NULL DEFAULT 'GET'",
        "category": "TEXT NOT NULL DEFAULT ''",
        "retry_count": "INTEGER NOT NULL DEFAULT 2",
        "timeout": "INTEGER NOT NULL DEFAULT 10",
        "enabled": "INTEGER NOT NULL DEFAULT 1",
        "last_error": "TEXT",
        "last_response_time": "REAL",
        "last_checked_at": "TEXT",
        "last_change_at": "TEXT",
        "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
        "consecutive_successes": "INTEGER NOT NULL DEFAULT 0",
        "expected_text": "TEXT",
        "forbidden_text": "TEXT",
        "ping_enabled": "INTEGER NOT NULL DEFAULT 0",
        "ping_mode": "TEXT NOT NULL DEFAULT 'or'",
        "ping_target": "TEXT",
        "last_error_category": "TEXT",
        "is_flapping": "INTEGER NOT NULL DEFAULT 0",
        "flapping_until": "TEXT",
        "updated_at": "TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP",
    }
    for column_name, column_type in required_columns.items():
        if column_name not in existing_columns:
            cursor.execute(f"ALTER TABLE monitors ADD COLUMN {column_name} {column_type}")


def _ensure_check_columns(cursor: sqlite3.Cursor) -> None:
    cursor.execute("PRAGMA table_info(checks)")
    existing_columns = {row["name"] for row in cursor.fetchall()}
    required_columns = {
        "error_category": "TEXT",
    }
    for column_name, column_type in required_columns.items():
        if column_name not in existing_columns:
            cursor.execute(f"ALTER TABLE checks ADD COLUMN {column_name} {column_type}")


def _ensure_incident_columns(cursor: sqlite3.Cursor) -> None:
    cursor.execute("PRAGMA table_info(incidents)")
    existing_columns = {row["name"] for row in cursor.fetchall()}
    required_columns = {
        "first_failed_at": "TEXT",
        "confirmed_down_at": "TEXT",
        "first_recovered_at": "TEXT",
        "confirmed_up_at": "TEXT",
        "confirmation_attempts": "INTEGER",
        "recovery_attempts": "INTEGER",
        "start_error_category": "TEXT",
        "end_error_category": "TEXT",
    }
    for column_name, column_type in required_columns.items():
        if column_name not in existing_columns:
            cursor.execute(f"ALTER TABLE incidents ADD COLUMN {column_name} {column_type}")


def _get_int_setting(cursor: sqlite3.Cursor, key: str, default: int) -> int:
    try:
        cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cursor.fetchone()
        if not row:
            return default
        raw = row["value"]
        parsed = deserialize_setting(raw)
        val = int(parsed)
        return val if val > 0 else default
    except Exception:
        return default


def _seed_default_settings(cursor: sqlite3.Cursor) -> None:
    for key, value in DEFAULT_SETTINGS.items():
        cursor.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (key, json.dumps(value)),
        )


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    return dict(row) if row is not None else None


def deserialize_setting(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def serialize_setting(value: Any) -> str:
    return json.dumps(value)


def get_settings() -> dict[str, Any]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM settings")
        settings = {row["key"]: deserialize_setting(row["value"]) for row in cursor.fetchall()}
    merged = DEFAULT_SETTINGS.copy()
    merged.update(settings)
    return merged


def update_settings(payload: dict[str, Any]) -> dict[str, Any]:
    allowed_keys = set(DEFAULT_SETTINGS.keys())
    filtered_payload = {key: value for key, value in payload.items() if key in allowed_keys}

    with closing(get_db()) as conn:
        cursor = conn.cursor()
        for key, value in filtered_payload.items():
            cursor.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, serialize_setting(value)),
            )
        conn.commit()

    return get_settings()


def get_monitor(monitor_id: int) -> Optional[dict[str, Any]]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM monitors WHERE id = ?", (monitor_id,))
        monitor = row_to_dict(cursor.fetchone())
        if monitor:
            monitor["categories"] = _get_monitor_categories(cursor, [monitor_id]).get(monitor_id, [])
            monitor["category"] = monitor["categories"][0] if monitor["categories"] else ""
    return monitor


def _normalize_categories(categories: Optional[list[str]], legacy_category: str = "") -> list[str]:
    values = [str(value or "").strip() for value in (categories or []) if str(value or "").strip()]
    if legacy_category and not values:
        values.append(legacy_category)
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        label = str(value or "").strip()
        key = label.casefold()
        if not label or key in seen:
            continue
        seen.add(key)
        normalized.append(label[:80])
    return normalized


def _get_monitor_categories(cursor: sqlite3.Cursor, monitor_ids: list[int]) -> dict[int, list[str]]:
    result = {int(monitor_id): [] for monitor_id in monitor_ids}
    if not monitor_ids:
        return result
    placeholders = ", ".join("?" for _ in monitor_ids)
    cursor.execute(
        f"""
        SELECT monitor_id, category
        FROM monitor_categories
        WHERE monitor_id IN ({placeholders})
        ORDER BY monitor_id, position, category COLLATE NOCASE
        """,
        tuple(monitor_ids),
    )
    for row in cursor.fetchall():
        result[int(row["monitor_id"])].append(str(row["category"]))
    return result


def _replace_monitor_categories(
    cursor: sqlite3.Cursor,
    monitor_id: int,
    categories: Optional[list[str]],
    legacy_category: str = "",
) -> list[str]:
    normalized = _normalize_categories(categories, legacy_category)
    cursor.execute("DELETE FROM monitor_categories WHERE monitor_id = ?", (monitor_id,))
    cursor.executemany(
        "INSERT INTO monitor_categories (monitor_id, category, position) VALUES (?, ?, ?)",
        [(monitor_id, category, position) for position, category in enumerate(normalized)],
    )
    return normalized


def list_monitor_options() -> list[dict[str, Any]]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM monitors ORDER BY id DESC")
        return [dict(row) for row in cursor.fetchall()]


def list_device_monitors() -> list[dict[str, Any]]:
    with closing(get_db()) as conn:
        rows = conn.execute(
            "SELECT id, name, parent_id, type, target, ping_enabled, ping_target FROM monitors ORDER BY name"
        )
        return [dict(row) for row in rows]


def list_monitor_schedule_entries() -> list[dict[str, Any]]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, enabled, interval
            FROM monitors
            ORDER BY id DESC
            """
        )
        return [dict(row) for row in cursor.fetchall()]


def list_monitor_incident_feed_options() -> list[dict[str, Any]]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, name, type, target, created_at
            FROM monitors
            ORDER BY id DESC
            """
        )
        return [dict(row) for row in cursor.fetchall()]


def get_monitor_summary() -> dict[str, int]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN enabled = 1 AND status = 'up' THEN 1 ELSE 0 END) AS up_count,
                SUM(CASE WHEN enabled = 1 AND status = 'down' THEN 1 ELSE 0 END) AS down_count,
                SUM(CASE WHEN enabled = 1 AND status = 'unknown' THEN 1 ELSE 0 END) AS unknown_count,
                SUM(CASE WHEN enabled = 0 THEN 1 ELSE 0 END) AS paused_count
            FROM monitors
            """
        )
        row = cursor.fetchone()
        return {
            "total": int((row["total"] if row and row["total"] is not None else 0) or 0),
            "up": int((row["up_count"] if row and row["up_count"] is not None else 0) or 0),
            "down": int((row["down_count"] if row and row["down_count"] is not None else 0) or 0),
            "unknown": int((row["unknown_count"] if row and row["unknown_count"] is not None else 0) or 0),
            "paused": int((row["paused_count"] if row and row["paused_count"] is not None else 0) or 0),
        }


def _uptime_counts(cursor: sqlite3.Cursor, monitor_ids: list[int], now: datetime) -> dict[int, sqlite3.Row]:
    """Count complete days from summaries and only read raw checks on the cutoff day."""
    cutoff = now - timedelta(days=30)
    placeholders = ", ".join("?" for _ in monitor_ids)
    rows = cursor.execute(
        f"""
        WITH daily AS (
            SELECT monitor_id, SUM(checks) AS checks_total, SUM(successes) AS up_total,
                   SUM(CASE WHEN day > ?1 THEN checks ELSE 0 END) AS recent_checks,
                   SUM(CASE WHEN day > ?1 THEN successes ELSE 0 END) AS recent_up,
                   MAX(day = ?1) AS has_boundary
            FROM check_counts_daily
            WHERE monitor_id IN ({placeholders})
            GROUP BY monitor_id
        )
        SELECT daily.monitor_id, checks_total, up_total,
               recent_checks + COUNT(c.id) AS checks_30d,
               recent_up + COUNT(CASE WHEN c.status = 'up' THEN 1 END) AS up_30d
        FROM daily
        LEFT JOIN checks c ON daily.has_boundary AND c.monitor_id = daily.monitor_id
             AND c.checked_at >= ? AND c.checked_at < ?
        GROUP BY daily.monitor_id
        """,
        (cutoff.date().isoformat(), *monitor_ids, cutoff.isoformat(), (cutoff.date() + timedelta(days=1)).isoformat()),
    )
    return {row["monitor_id"]: row for row in rows}


def list_status_wall_monitors(include_details: bool = True) -> list[dict[str, Any]]:
    """Return wall data without scanning the complete check history."""
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                id, name, target, category, type, ping_enabled, ping_mode, ping_target,
                status, enabled, last_response_time, last_checked_at, interval, alert_deferred
            FROM monitors
            ORDER BY id DESC
            """
        )
        monitors = [dict(row) for row in cursor.fetchall()]
        category_map = _get_monitor_categories(cursor, [int(monitor["id"]) for monitor in monitors])
        for monitor in monitors:
            monitor["categories"] = category_map.get(int(monitor["id"]), [])
            monitor["category"] = monitor["categories"][0] if monitor["categories"] else ""
        if not include_details or not monitors:
            for monitor in monitors:
                monitor["history"] = []
                monitor["uptime_30d"] = None
            return monitors

        monitor_ids = [int(monitor["id"]) for monitor in monitors]
        uptime_rows = _uptime_counts(cursor, monitor_ids, datetime.now(timezone.utc).replace(microsecond=0))

        for monitor in monitors:
            monitor_id = int(monitor["id"])
            cursor.execute(
                """
                SELECT status
                FROM checks
                WHERE monitor_id = ?
                ORDER BY checked_at DESC, id DESC
                LIMIT 12
                """,
                (monitor_id,),
            )
            monitor["history"] = [row["status"] for row in reversed(cursor.fetchall())]
            uptime_row = uptime_rows.get(monitor_id)
            check_count = int(uptime_row["checks_30d"] or 0) if uptime_row else 0
            up_count = int(uptime_row["up_30d"] or 0) if uptime_row else 0
            monitor["uptime_30d"] = round((up_count / check_count) * 100, 1) if check_count else None

        return monitors


def get_monitor_group_summary() -> list[dict[str, Any]]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            WITH normalized AS (
                SELECT
                    COALESCE(mc.category, 'Ohne Kategorie') AS raw_label,
                    LOWER(COALESCE(mc.category, '__none__')) AS key,
                    m.enabled,
                    m.status
                FROM monitors m
                LEFT JOIN monitor_categories mc ON mc.monitor_id = m.id
            )
            SELECT
                CASE WHEN key = '__none__' THEN 'Ohne Kategorie' ELSE MIN(raw_label) END AS label,
                key,
                COUNT(*) AS total,
                SUM(CASE WHEN enabled = 1 AND status = 'up' THEN 1 ELSE 0 END) AS up_count,
                SUM(CASE WHEN enabled = 1 AND status = 'down' THEN 1 ELSE 0 END) AS down_count,
                SUM(CASE WHEN enabled = 1 AND status = 'unknown' THEN 1 ELSE 0 END) AS unknown_count,
                SUM(CASE WHEN enabled = 0 THEN 1 ELSE 0 END) AS paused_count
            FROM normalized
            GROUP BY key
            ORDER BY down_count DESC, unknown_count DESC, label COLLATE NOCASE ASC
            """
        )
        return [
            {
                "label": row["label"],
                "key": row["key"],
                "total": int(row["total"] or 0),
                "up": int(row["up_count"] or 0),
                "down": int(row["down_count"] or 0),
                "unknown": int(row["unknown_count"] or 0),
                "paused": int(row["paused_count"] or 0),
            }
            for row in cursor.fetchall()
        ]


def list_monitors(
    monitor_ids: Optional[list[int]] = None,
    include_heavy_details: bool = False,
    include_uptime_rollups: bool = True,
) -> list[dict[str, Any]]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        if monitor_ids:
            placeholders = ", ".join("?" for _ in monitor_ids)
            cursor.execute(
                f"SELECT * FROM monitors WHERE id IN ({placeholders}) ORDER BY id DESC",
                tuple(monitor_ids),
            )
        else:
            cursor.execute("SELECT * FROM monitors ORDER BY id DESC")
        monitors = [dict(row) for row in cursor.fetchall()]
        if not monitors:
            return []

        resolved_monitor_ids = [monitor["id"] for monitor in monitors]
        category_map = _get_monitor_categories(cursor, resolved_monitor_ids)
        for monitor in monitors:
            monitor["categories"] = category_map.get(int(monitor["id"]), [])
            monitor["category"] = monitor["categories"][0] if monitor["categories"] else ""
        placeholders = ", ".join("?" for _ in resolved_monitor_ids)

        now_dt = datetime.now(timezone.utc).replace(microsecond=0)

        recent_checks_by_monitor: dict[int, list[sqlite3.Row]] = {monitor_id: [] for monitor_id in resolved_monitor_ids}
        last_success_map: dict[int, Optional[str]] = {}
        last_down_map: dict[int, Optional[str]] = {}
        for monitor_id in resolved_monitor_ids:
            cursor.execute(
                """
                SELECT monitor_id, status, response_time, checked_at
                FROM checks
                WHERE monitor_id = ?
                ORDER BY checked_at DESC, id DESC
                LIMIT ?
                """,
                (monitor_id, HISTORY_LIMIT),
            )
            recent_checks_by_monitor[monitor_id] = cursor.fetchall()
            for status, target in (("up", last_success_map), ("down", last_down_map)):
                cursor.execute(
                    """
                    SELECT checked_at
                    FROM checks
                    WHERE monitor_id = ? AND status = ?
                    ORDER BY checked_at DESC, id DESC
                    LIMIT 1
                    """,
                    (monitor_id, status),
                )
                row = cursor.fetchone()
                target[monitor_id] = row["checked_at"] if row else None

        uptime_rollup_map = _uptime_counts(cursor, resolved_monitor_ids, now_dt) if include_uptime_rollups else {}

        incident_rows_by_monitor: dict[int, list[sqlite3.Row]] = {}
        if include_heavy_details:
            cutoff_7d = (now_dt - timedelta(days=7)).isoformat()
            cursor.execute(
                f"""
                SELECT monitor_id, started_at, ended_at
                FROM incidents
                WHERE monitor_id IN ({placeholders})
                  AND started_at <= ?
                  AND (ended_at IS NULL OR ended_at >= ?)
                ORDER BY monitor_id ASC, started_at ASC, id ASC
                """,
                (*resolved_monitor_ids, now_dt.isoformat(), cutoff_7d),
            )
            incident_rows_by_monitor = {monitor_id: [] for monitor_id in resolved_monitor_ids}
            for row in cursor.fetchall():
                incident_rows_by_monitor[row["monitor_id"]].append(row)

        for monitor in monitors:
            rows = list(reversed(recent_checks_by_monitor.get(monitor["id"], [])))
            monitor["history"] = [r["status"] for r in rows]
            recent_statuses = [row["status"] for row in recent_checks_by_monitor.get(monitor["id"], [])]
            total = len(recent_statuses)
            up_count = sum(1 for status in recent_statuses if status == "up")
            monitor["uptime_percentage"] = round((up_count / total) * 100, 1) if total else None

            monitor["last_success_at"] = last_success_map.get(monitor["id"])
            monitor["last_down_at"] = last_down_map.get(monitor["id"])
            rollup = uptime_rollup_map.get(monitor["id"])
            if rollup:
                total_checks = int(rollup["checks_total"] or 0)
                total_up = int(rollup["up_total"] or 0)
                checks_30d = int(rollup["checks_30d"] or 0)
                up_30d = int(rollup["up_30d"] or 0)
                monitor["uptime_since_created"] = round((total_up / total_checks) * 100, 1) if total_checks else None
                monitor["uptime_30d"] = round((up_30d / checks_30d) * 100, 1) if checks_30d else None
            else:
                monitor["uptime_since_created"] = None
                monitor["uptime_30d"] = None
            if include_heavy_details:
                monitor["chart_data_json"] = json.dumps([
                    {"x": r["checked_at"], "y": r["response_time"]}
                    for r in rows
                ])
                monitor["sla"] = {
                    "7d": _compute_sla_window_from_rows(incident_rows_by_monitor.get(monitor["id"], []), 7, now_dt),
                }

    return monitors


def _compute_sla_window_from_rows(
    incidents: list[sqlite3.Row],
    window_days: int,
    now: datetime,
) -> dict[str, Any]:
    window_days = max(1, int(window_days))
    window_start = now - timedelta(days=window_days)
    window_seconds = (now - window_start).total_seconds()

    downtime_seconds = 0.0
    incident_count = 0
    mttr_durations: list[float] = []

    for row in incidents:
        started = _parse_iso(row["started_at"]) or window_start
        ended = _parse_iso(row["ended_at"]) or now

        overlap_start = max(started, window_start)
        overlap_end = min(ended, now)
        if overlap_end <= overlap_start:
            continue

        incident_count += 1
        downtime_seconds += (overlap_end - overlap_start).total_seconds()

        if row["ended_at"] is not None:
            mttr_durations.append((ended - started).total_seconds())

    downtime_seconds = min(downtime_seconds, window_seconds)
    uptime_ratio = 1.0 if window_seconds <= 0 else max(0.0, (window_seconds - downtime_seconds) / window_seconds)
    uptime_pct = round(uptime_ratio * 100.0, 3)
    mttr_seconds = (sum(mttr_durations) / len(mttr_durations)) if mttr_durations else None

    return {
        "window_days": window_days,
        "uptime_pct": uptime_pct,
        "incident_count": incident_count,
        "downtime_seconds": int(round(downtime_seconds)),
        "downtime_human": _format_duration_seconds(downtime_seconds),
        "mttr_seconds": int(round(mttr_seconds)) if mttr_seconds is not None else None,
        "mttr_human": _format_duration_seconds(mttr_seconds),
    }


def _set_parent(cursor: sqlite3.Cursor, monitor_id: int, parent_id: Optional[int]) -> None:
    if parent_id is not None:
        ancestors = cursor.execute(
            """
            WITH RECURSIVE ancestors(id, parent_id) AS (
                SELECT id, parent_id FROM monitors WHERE id = ?
                UNION
                SELECT m.id, m.parent_id FROM monitors m JOIN ancestors a ON m.id = a.parent_id
            )
            SELECT id FROM ancestors
            """,
            (parent_id,),
        ).fetchall()
        if not ancestors:
            raise ValueError("Der übergeordnete Monitor existiert nicht mehr.")
        if any(row["id"] == monitor_id for row in ancestors):
            raise ValueError("Diese Abhängigkeit würde einen Kreis bilden.")
    cursor.execute("UPDATE monitors SET parent_id = ? WHERE id = ?", (parent_id, monitor_id))


def create_monitor(
    name: str,
    category: str,
    monitor_type: str,
    target: str,
    ping_enabled: bool,
    ping_mode: str,
    ping_target: str,
    http_method: str,
    retry_count: int,
    interval: int,
    timeout: int,
    expected_text: str = "",
    forbidden_text: str = "",
    enabled: bool = True,
    categories: Optional[list[str]] = None,
    parent_id: Optional[int] = None,
) -> int:
    if monitor_type == "tcp":
        parse_tcp_target(target)
    now = utc_now()
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO monitors (
                name, category, type, target, ping_enabled, ping_mode, ping_target, http_method, retry_count, interval, timeout,
                expected_text, forbidden_text, enabled, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unknown', ?, ?)
            """,
            (
                name.strip(),
                category.strip(),
                monitor_type,
                target.strip(),
                int(ping_enabled),
                "and" if str(ping_mode).lower() == "and" else "or",
                ping_target.strip() or None,
                http_method.strip().upper(),
                max(0, int(retry_count)),
                interval,
                timeout,
                expected_text.strip() or None,
                forbidden_text.strip() or None,
                int(enabled),
                now,
                now,
            ),
        )
        monitor_id = cursor.lastrowid
        _set_parent(cursor, int(monitor_id), parent_id)
        normalized_categories = _replace_monitor_categories(cursor, int(monitor_id), categories, category)
        cursor.execute(
            "UPDATE monitors SET category = ? WHERE id = ?",
            (normalized_categories[0] if normalized_categories else "", monitor_id),
        )
        conn.commit()
    return monitor_id


def update_monitor(
    monitor_id: int,
    name: str,
    category: str,
    monitor_type: str,
    target: str,
    ping_enabled: bool,
    ping_mode: str,
    ping_target: str,
    http_method: str,
    retry_count: int,
    interval: int,
    timeout: int,
    expected_text: str = "",
    forbidden_text: str = "",
    categories: Optional[list[str]] = None,
    parent_id: Optional[int] = None,
) -> None:
    if monitor_type == "tcp":
        parse_tcp_target(target)
    now = utc_now()
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE monitors
            SET name = ?,
                category = ?,
                type = ?,
                target = ?,
                ping_enabled = ?,
                ping_mode = ?,
                ping_target = ?,
                http_method = ?,
                retry_count = ?,
                interval = ?,
                timeout = ?,
                expected_text = ?,
                forbidden_text = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                name.strip(),
                category.strip(),
                monitor_type,
                target.strip(),
                int(ping_enabled),
                "and" if str(ping_mode).lower() == "and" else "or",
                ping_target.strip() or None,
                http_method.strip().upper(),
                max(0, int(retry_count)),
                interval,
                timeout,
                expected_text.strip() or None,
                forbidden_text.strip() or None,
                now,
                monitor_id,
            ),
        )
        _set_parent(cursor, monitor_id, parent_id)
        normalized_categories = _replace_monitor_categories(cursor, monitor_id, categories, category)
        cursor.execute(
            "UPDATE monitors SET category = ? WHERE id = ?",
            (normalized_categories[0] if normalized_categories else "", monitor_id),
        )
        conn.commit()


def set_monitor_enabled(monitor_id: int, enabled: bool) -> None:
    now = utc_now()
    with closing(get_db()) as conn:
        conn.execute(
            """
            UPDATE monitors
            SET enabled = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (int(enabled), now, monitor_id),
        )
        conn.commit()


def delete_monitor(monitor_id: int) -> None:
    with closing(get_db()) as conn:
        conn.execute("DELETE FROM monitors WHERE id = ?", (monitor_id,))
        conn.commit()


def cleanup_old_checks(days: Optional[int] = None, batch_size: int = 10_000) -> int:
    if days is None:
        try:
            settings = get_settings()
            days = max(1, int(settings.get("retention_days", DEFAULT_SETTINGS["retention_days"])))
        except Exception:
            days = int(DEFAULT_SETTINGS["retention_days"])
    cutoff = (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=days)).isoformat()
    batch_size = max(100, int(batch_size))
    deleted_total = 0
    scanned_total = 0
    next_progress_log = 100_000
    last_id = 0
    with closing(get_db()) as conn:
        while True:
            row = conn.execute(
                """
                SELECT MAX(id) AS batch_end
                FROM (
                    SELECT id FROM checks WHERE id > ? ORDER BY id LIMIT ?
                )
                """,
                (last_id, batch_size),
            ).fetchone()
            batch_end = int(row["batch_end"] or 0) if row else 0
            if not batch_end:
                break
            cursor = conn.execute(
                "DELETE FROM checks WHERE id > ? AND id <= ? AND checked_at < ?",
                (last_id, batch_end, cutoff),
            )
            deleted_total += max(0, int(cursor.rowcount or 0))
            conn.commit()
            scanned_total += batch_size
            last_id = batch_end
            if scanned_total >= next_progress_log:
                logger.info(
                    "database_cleanup_progress scanned=%s deleted=%s last_id=%s",
                    scanned_total,
                    deleted_total,
                    last_id,
                )
                next_progress_log += 100_000
            # Let regular monitor writes acquire SQLite's single writer lock.
            time.sleep(0.05)
        conn.execute("PRAGMA optimize")
        try:
            conn.execute("PRAGMA incremental_vacuum(5000)")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        return deleted_total


def get_recent_logs(monitor_id: int, limit: int = 8) -> list[dict[str, Any]]:
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, status, response_time, error_msg, error_category, checked_at
            FROM checks
            WHERE monitor_id = ?
            ORDER BY checked_at DESC, id DESC
            LIMIT ?
            """,
            (monitor_id, limit),
        )
        return [dict(row) for row in cursor.fetchall()]


def get_recent_logs_for_monitors(monitor_ids: list[int], limit: int = 8, window_days: int = 7) -> dict[int, list[dict[str, Any]]]:
    grouped_logs: dict[int, list[dict[str, Any]]] = {monitor_id: [] for monitor_id in monitor_ids}
    if not grouped_logs or limit <= 0:
        return grouped_logs

    cutoff = (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=max(1, window_days))).isoformat()
    # The monitor/time index lets each lookup stop at the limit, even with years of history.
    with closing(get_db()) as conn:
        conn.execute("BEGIN")
        for monitor_id in grouped_logs:
            rows = conn.execute(
                """
                SELECT monitor_id, id, status, response_time, error_msg, error_category, checked_at
                FROM checks
                WHERE monitor_id = ? AND checked_at >= ?
                ORDER BY checked_at DESC, id DESC
                LIMIT ?
                """,
                (monitor_id, cutoff, limit),
            )
            grouped_logs[monitor_id] = [dict(row) for row in rows]

    return grouped_logs


def _get_first_recent_status_at(
    cursor: sqlite3.Cursor,
    monitor_id: int,
    status: str,
    count: int,
    fallback: str,
) -> str:
    if count <= 1:
        return fallback
    cursor.execute(
        """
        SELECT checked_at
        FROM checks
        WHERE monitor_id = ? AND status = ?
        ORDER BY checked_at DESC, id DESC
        LIMIT ?
        """,
        (monitor_id, status, count),
    )
    rows = cursor.fetchall()
    if len(rows) < count:
        return fallback
    return rows[-1]["checked_at"] or fallback


def _detect_flapping(
    cursor: sqlite3.Cursor,
    monitor_id: int,
    timestamp: str,
    window_minutes: int,
    transition_threshold: int,
) -> tuple[bool, Optional[str]]:
    now_dt = _parse_iso(timestamp) or datetime.now(timezone.utc).replace(microsecond=0)
    window_minutes = max(1, int(window_minutes))
    transition_threshold = max(2, int(transition_threshold))
    cutoff = (now_dt - timedelta(minutes=window_minutes)).isoformat()
    cursor.execute(
        """
        SELECT started_at, ended_at
        FROM incidents
        WHERE monitor_id = ?
          AND (started_at >= ? OR ended_at >= ?)
        """,
        (monitor_id, cutoff, cutoff),
    )
    transitions = 0
    for row in cursor.fetchall():
        if row["started_at"] and row["started_at"] >= cutoff:
            transitions += 1
        if row["ended_at"] and row["ended_at"] >= cutoff:
            transitions += 1
    if transitions >= transition_threshold:
        return True, (now_dt + timedelta(minutes=window_minutes)).isoformat()
    return False, None


def _down_ancestor(cursor: sqlite3.Cursor, monitor_id: int) -> bool:
    return cursor.execute(
        """
        WITH RECURSIVE ancestors(id) AS (
            SELECT parent_id FROM monitors WHERE id = ?
            UNION
            SELECT m.parent_id FROM monitors m JOIN ancestors a ON m.id = a.id
        )
        SELECT 1 FROM ancestors a JOIN monitors m ON m.id = a.id
        WHERE m.enabled = 1 AND m.status = 'down' LIMIT 1
        """,
        (monitor_id,),
    ).fetchone() is not None


def filter_notification_batch(items: list[tuple[dict, dict]]) -> list[tuple[dict, dict]]:
    """A parent may have failed after its child during the same batching window."""
    with closing(get_db()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        skipped = set()
        filtered = []
        for monitor, result in items:
            mid = monitor["id"]
            if result["status"] == "down" and _down_ancestor(cursor, mid):
                skipped.add(mid)
                cursor.execute(
                    "UPDATE monitors SET alert_deferred = 1 WHERE id = ? AND status = 'down'", (mid,)
                )
            elif mid in skipped and result["status"] == "up":
                skipped.remove(mid)
            else:
                filtered.append((monitor, result))
        conn.commit()
        return filtered


def log_check_result(
    monitor_id: int,
    new_status: str,
    response_time: Optional[float],
    error_msg: Optional[str],
    error_category: Optional[str] = None,
    checked_at: Optional[str] = None,
) -> dict[str, Any]:
    timestamp = checked_at or utc_now()
    with closing(get_db()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT status, consecutive_failures, consecutive_successes, flapping_until, parent_id, alert_deferred
            FROM monitors
            WHERE id = ?
            """,
            (monitor_id,),
        )
        current_row = cursor.fetchone()
        previous_status = current_row["status"] if current_row else "unknown"
        previous_failures = int(current_row["consecutive_failures"] or 0) if current_row else 0
        previous_successes = int(current_row["consecutive_successes"] or 0) if current_row else 0
        down_threshold = _get_int_setting(
            cursor,
            "down_failures_threshold",
            int(DEFAULT_SETTINGS.get("down_failures_threshold", 3)),
        )
        up_threshold = _get_int_setting(
            cursor,
            "up_successes_threshold",
            int(DEFAULT_SETTINGS.get("up_successes_threshold", 1)),
        )
        flapping_window = _get_int_setting(
            cursor,
            "flapping_window_minutes",
            int(DEFAULT_SETTINGS.get("flapping_window_minutes", 15)),
        )
        flapping_threshold = _get_int_setting(
            cursor,
            "flapping_transition_threshold",
            int(DEFAULT_SETTINGS.get("flapping_transition_threshold", 3)),
        )

        raw_status = (new_status or "unknown").strip().lower()
        effective_status = previous_status

        if raw_status == "up":
            consecutive_failures = 0
            consecutive_successes = previous_successes + 1 if previous_status == "down" else 0
            if previous_status == "down" and consecutive_successes < up_threshold:
                effective_status = "down"
            else:
                effective_status = "up"
        elif raw_status == "down":
            consecutive_failures = previous_failures + 1
            consecutive_successes = 0
            if previous_status == "down" or consecutive_failures >= down_threshold:
                effective_status = "down"
            else:
                effective_status = previous_status
        else:
            consecutive_failures = previous_failures
            consecutive_successes = previous_successes
            effective_status = previous_status

        status_changed = previous_status != effective_status and previous_status != "unknown"
        deferred = bool(current_row and current_row["alert_deferred"])
        notify = status_changed
        if effective_status == "down" and (previous_status != "down" or deferred):
            blocked = current_row["parent_id"] is not None and _down_ancestor(cursor, monitor_id)
            # A successful check awaiting the recovery threshold is not a new failure.
            notify = (status_changed or deferred) and not blocked and raw_status == "down"
            deferred = blocked or (deferred and raw_status != "down")
        elif effective_status == "up" and deferred:
            # No recovery message for an outage that was never announced.
            deferred = notify = False

        cursor.execute(
            """
            INSERT INTO checks (monitor_id, status, response_time, error_msg, error_category, checked_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (monitor_id, raw_status, response_time, error_msg, error_category, timestamp),
        )

        check_id = cursor.lastrowid
        dependent_count = 0
        if notify and effective_status == "down":
            dependent_count = cursor.execute(
                """
                WITH RECURSIVE children(id, enabled) AS (
                    SELECT id, enabled FROM monitors WHERE parent_id = ?
                    UNION
                    SELECT m.id, m.enabled FROM monitors m JOIN children c ON m.parent_id = c.id
                )
                SELECT COUNT(*) FROM children WHERE enabled = 1
                """,
                (monitor_id,),
            ).fetchone()[0]
        first_failed_at = None
        confirmed_down_at = None
        first_recovered_at = None
        confirmed_up_at = None

        if status_changed and effective_status == "down":
            first_failed_at = _get_first_recent_status_at(
                cursor, monitor_id, "down", consecutive_failures, timestamp
            )
            confirmed_down_at = timestamp
        elif status_changed and effective_status == "up":
            first_recovered_at = _get_first_recent_status_at(
                cursor, monitor_id, "up", max(1, consecutive_successes), timestamp
            )
            confirmed_up_at = timestamp

        _update_incidents_for_status_change(
            cursor,
            monitor_id=monitor_id,
            previous_status=previous_status,
            new_status=effective_status,
            timestamp=timestamp,
            check_id=check_id,
            error_msg=error_msg,
            error_category=error_category,
            first_failed_at=first_failed_at,
            confirmed_down_at=confirmed_down_at,
            first_recovered_at=first_recovered_at,
            confirmed_up_at=confirmed_up_at,
            confirmation_attempts=consecutive_failures,
            recovery_attempts=consecutive_successes,
        )

        is_flapping = False
        flapping_until = current_row["flapping_until"] if current_row else None
        if status_changed:
            is_flapping, detected_until = _detect_flapping(
                cursor,
                monitor_id,
                timestamp,
                flapping_window,
                flapping_threshold,
            )
            if detected_until:
                flapping_until = detected_until
        elif flapping_until:
            until_dt = _parse_iso(flapping_until)
            now_dt = _parse_iso(timestamp) or datetime.now(timezone.utc)
            is_flapping = bool(until_dt and until_dt > now_dt)

        cursor.execute(
            """
            UPDATE monitors
            SET status = ?,
                last_error = ?,
                last_error_category = ?,
                last_response_time = ?,
                last_checked_at = ?,
                last_change_at = CASE
                    WHEN status <> ? THEN ?
                    ELSE last_change_at
                END,
                consecutive_failures = ?,
                consecutive_successes = ?,
                is_flapping = ?,
                flapping_until = ?,
                alert_deferred = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                effective_status,
                error_msg,
                error_category,
                response_time,
                timestamp,
                effective_status,
                timestamp,
                consecutive_failures,
                consecutive_successes,
                int(is_flapping),
                flapping_until,
                int(deferred),
                timestamp,
                monitor_id,
            ),
        )
        conn.commit()

    return {
        "monitor_id": monitor_id,
        "previous_status": previous_status,
        "status": effective_status,
        "status_changed": status_changed,
        "notify": notify,
        "dependent_count": dependent_count,
        "checked_at": timestamp,
        "check_id": check_id,
        "error_msg": error_msg,
        "error_category": error_category,
        "response_time": response_time,
        "raw_status": raw_status,
        "consecutive_failures": consecutive_failures,
        "consecutive_successes": consecutive_successes,
        "down_failures_threshold": down_threshold,
        "up_successes_threshold": up_threshold,
        "first_failed_at": first_failed_at,
        "confirmed_down_at": confirmed_down_at,
        "first_recovered_at": first_recovered_at,
        "confirmed_up_at": confirmed_up_at,
        "is_flapping": is_flapping,
        "flapping_until": flapping_until,
    }


def _update_incidents_for_status_change(
    cursor: sqlite3.Cursor,
    monitor_id: int,
    previous_status: str,
    new_status: str,
    timestamp: str,
    check_id: int,
    error_msg: Optional[str],
    error_category: Optional[str],
    first_failed_at: Optional[str],
    confirmed_down_at: Optional[str],
    first_recovered_at: Optional[str],
    confirmed_up_at: Optional[str],
    confirmation_attempts: int,
    recovery_attempts: int,
) -> None:
    if previous_status == new_status:
        return
    if previous_status == "unknown":
        return

    now = timestamp

    if new_status == "down" and previous_status != "down":
        cursor.execute(
            """
            SELECT id
            FROM incidents
            WHERE monitor_id = ? AND ended_at IS NULL
            ORDER BY started_at DESC, id DESC
            LIMIT 1
            """,
            (monitor_id,),
        )
        existing = cursor.fetchone()
        if existing is None:
            cursor.execute(
                """
                INSERT INTO incidents (
                    monitor_id, started_at, ended_at, start_check_id, end_check_id,
                    start_error_msg, end_error_msg, first_failed_at, confirmed_down_at,
                    confirmation_attempts, start_error_category, updated_at
                ) VALUES (?, ?, NULL, ?, NULL, ?, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    monitor_id,
                    confirmed_down_at or now,
                    check_id,
                    error_msg,
                    first_failed_at,
                    confirmed_down_at or now,
                    confirmation_attempts,
                    error_category,
                    now,
                ),
            )
        return

    if new_status == "up" and previous_status == "down":
        cursor.execute(
            """
            SELECT id
            FROM incidents
            WHERE monitor_id = ? AND ended_at IS NULL
            ORDER BY started_at DESC, id DESC
            LIMIT 1
            """,
            (monitor_id,),
        )
        open_row = cursor.fetchone()
        if open_row is not None:
            cursor.execute(
                """
                UPDATE incidents
                SET ended_at = ?,
                    end_check_id = ?,
                    end_error_msg = ?,
                    first_recovered_at = ?,
                    confirmed_up_at = ?,
                    recovery_attempts = ?,
                    end_error_category = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    confirmed_up_at or now,
                    check_id,
                    error_msg,
                    first_recovered_at,
                    confirmed_up_at or now,
                    recovery_attempts,
                    error_category,
                    now,
                    open_row["id"],
                ),
            )


def list_incidents(
    monitor_id: Optional[int] = None,
    status: str = "all",
    since_days: Optional[int] = 7,
    limit: int = 200,
) -> list[dict[str, Any]]:
    status = (status or "all").strip().lower()
    if status not in {"all", "open", "closed"}:
        status = "all"
    since_days = since_days if since_days is None else max(1, since_days)

    where_parts: list[str] = []
    params: list[Any] = []

    if monitor_id is not None:
        where_parts.append("i.monitor_id = ?")
        params.append(monitor_id)

    if status == "open":
        where_parts.append("i.ended_at IS NULL")
    elif status == "closed":
        where_parts.append("i.ended_at IS NOT NULL")

    if since_days is not None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=since_days)).replace(microsecond=0).isoformat()
        where_parts.append("i.started_at >= ?")
        params.append(cutoff)

    where_sql = " WHERE " + " AND ".join(where_parts) if where_parts else ""

    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT
                i.id,
                i.monitor_id,
                i.started_at,
                i.ended_at,
                i.start_error_msg,
                i.end_error_msg,
                i.first_failed_at,
                i.confirmed_down_at,
                i.first_recovered_at,
                i.confirmed_up_at,
                i.confirmation_attempts,
                i.recovery_attempts,
                i.start_error_category,
                i.end_error_category,
                m.name AS monitor_name,
                m.type AS monitor_type,
                m.target AS monitor_target
            FROM incidents i
            JOIN monitors m ON m.id = i.monitor_id
            {where_sql}
            ORDER BY COALESCE(i.ended_at, i.started_at) DESC, i.id DESC
            LIMIT ?
            """,
            (*params, limit),
        )
        return [dict(row) for row in cursor.fetchall()]


def export_backup(include_secrets: bool = False) -> dict[str, Any]:
    cutoff = _backup_history_cutoff()
    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM monitors ORDER BY id ASC")
        monitors = [dict(row) for row in cursor.fetchall()]
        category_map = _get_monitor_categories(cursor, [int(monitor["id"]) for monitor in monitors])
        for monitor in monitors:
            monitor["categories"] = category_map.get(int(monitor["id"]), [])
        cursor.execute(
            "SELECT * FROM checks WHERE checked_at >= ? ORDER BY id ASC",
            (cutoff.isoformat(),),
        )
        checks = [dict(row) for row in cursor.fetchall()]
        cursor.execute(
            """
            SELECT * FROM incidents
            WHERE ended_at IS NULL OR ended_at >= ?
            ORDER BY id ASC
            """,
            (cutoff.isoformat(),),
        )
        incidents = [dict(row) for row in cursor.fetchall()]
        cursor.execute("SELECT key, value FROM settings ORDER BY key ASC")
        settings = {row["key"]: deserialize_setting(row["value"]) for row in cursor.fetchall()}
        if not include_secrets:
            settings = {key: value for key, value in settings.items() if key not in SECRET_SETTING_KEYS}

    return {
        "version": 1,
        "exported_at": utc_now(),
        "history_window_hours": BACKUP_HISTORY_HOURS,
        "secrets_included": include_secrets,
        "monitors": monitors,
        "checks": checks,
        "incidents": incidents,
        "settings": settings,
    }


def import_backup(payload: dict[str, Any]) -> None:
    monitors = payload.get("monitors", [])
    cutoff = _backup_history_cutoff()
    checks = [
        check
        for check in payload.get("checks", [])
        if _is_within_backup_history(check.get("checked_at"), cutoff)
    ]
    incidents = [
        incident
        for incident in payload.get("incidents", [])
        if incident.get("ended_at") is None
        or _is_within_backup_history(incident.get("ended_at"), cutoff)
    ]
    settings = payload.get("settings", {})
    imported_check_ids = {check.get("id") for check in checks if check.get("id") is not None}

    with closing(get_db()) as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM checks")
        cursor.execute("DELETE FROM incidents")
        cursor.execute("DELETE FROM monitor_categories")
        cursor.execute("DELETE FROM monitors")
        cursor.execute("DELETE FROM settings")
        _seed_default_settings(cursor)

        for key, value in settings.items():
            if key in DEFAULT_SETTINGS:
                cursor.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                    (key, serialize_setting(value)),
                )

        for monitor in monitors:
            if monitor["type"] == "tcp":
                parse_tcp_target(monitor["target"])
            cursor.execute(
                """
                INSERT INTO monitors (
                    id, name, category, type, target, http_method, retry_count, interval, timeout,
                    enabled, status, last_error, last_error_category, last_response_time,
                    last_checked_at, last_change_at, consecutive_failures, consecutive_successes,
                    expected_text, forbidden_text, ping_enabled, ping_mode, ping_target, is_flapping, flapping_until, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    monitor.get("id"),
                    monitor["name"],
                    str(monitor.get("category") or "").strip(),
                    monitor["type"],
                    monitor["target"],
                    str(monitor.get("http_method", "GET")).upper(),
                    int(monitor.get("retry_count", 2) or 0),
                    monitor.get("interval", 60),
                    monitor.get("timeout", 10),
                    int(bool(monitor.get("enabled", True))),
                    monitor.get("status", "unknown"),
                    monitor.get("last_error"),
                    monitor.get("last_error_category"),
                    monitor.get("last_response_time"),
                    monitor.get("last_checked_at"),
                    monitor.get("last_change_at"),
                    int(monitor.get("consecutive_failures", 0) or 0),
                    int(monitor.get("consecutive_successes", 0) or 0),
                    monitor.get("expected_text"),
                    monitor.get("forbidden_text"),
                    int(bool(monitor.get("ping_enabled", False))),
                    "and" if str(monitor.get("ping_mode", "or")).lower() == "and" else "or",
                    monitor.get("ping_target"),
                    int(bool(monitor.get("is_flapping", False))),
                    monitor.get("flapping_until"),
                    monitor.get("created_at", utc_now()),
                    monitor.get("updated_at", utc_now()),
                ),
            )
            imported_categories = _normalize_categories(
                monitor.get("categories") if isinstance(monitor.get("categories"), list) else None,
                str(monitor.get("category") or ""),
            )
            _replace_monitor_categories(cursor, int(monitor.get("id")), imported_categories)
            cursor.execute(
                "UPDATE monitors SET category = ? WHERE id = ?",
                (imported_categories[0] if imported_categories else "", monitor.get("id")),
            )

        # Parents may follow their children in the backup.
        for monitor in monitors:
            if monitor.get("parent_id") is not None:
                _set_parent(cursor, int(monitor["id"]), int(monitor["parent_id"]))
            if monitor.get("alert_deferred") and monitor.get("status") == "down":
                cursor.execute("UPDATE monitors SET alert_deferred = 1 WHERE id = ?", (monitor["id"],))

        for check in checks:
            cursor.execute(
                """
                INSERT INTO checks (id, monitor_id, status, response_time, error_msg, error_category, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    check.get("id"),
                    check["monitor_id"],
                    check["status"],
                    check.get("response_time"),
                    check.get("error_msg"),
                    check.get("error_category"),
                    check.get("checked_at", utc_now()),
                ),
            )

        for incident in incidents:
            cursor.execute(
                """
                INSERT INTO incidents (
                    id, monitor_id, started_at, ended_at, start_check_id, end_check_id,
                    start_error_msg, end_error_msg, first_failed_at, confirmed_down_at,
                    first_recovered_at, confirmed_up_at, confirmation_attempts, recovery_attempts,
                    start_error_category, end_error_category, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    incident.get("id"),
                    incident["monitor_id"],
                    incident.get("started_at", utc_now()),
                    incident.get("ended_at"),
                    incident.get("start_check_id") if incident.get("start_check_id") in imported_check_ids else None,
                    incident.get("end_check_id") if incident.get("end_check_id") in imported_check_ids else None,
                    incident.get("start_error_msg"),
                    incident.get("end_error_msg"),
                    incident.get("first_failed_at"),
                    incident.get("confirmed_down_at"),
                    incident.get("first_recovered_at"),
                    incident.get("confirmed_up_at"),
                    incident.get("confirmation_attempts"),
                    incident.get("recovery_attempts"),
                    incident.get("start_error_category"),
                    incident.get("end_error_category"),
                    incident.get("created_at", utc_now()),
                    incident.get("updated_at", utc_now()),
                ),
            )

        conn.commit()
