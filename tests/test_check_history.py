import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import database
import keepup_migrations


class CheckHistoryTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = patch.object(database, "DATABASE_URL", Path(tmpdir.name) / "keepup.db")
        db_path.start()
        self.addCleanup(db_path.stop)
        self.now = datetime(2026, 8, 20, 12, 30, tzinfo=timezone.utc)
        clock = patch.object(database, "datetime", wraps=datetime)
        clock.start().now.return_value = self.now
        self.addCleanup(clock.stop)
        # Start with the original schema so migration has existing data to count.
        with patch.object(keepup_migrations, "MIGRATIONS", keepup_migrations.MIGRATIONS[:1]):
            database.init_db()
        with closing(database.get_db()) as conn, conn:
            conn.executemany(
                "INSERT INTO monitors (id, name, type, target) VALUES (?, ?, 'ping', 'localhost')",
                [(1, "A"), (2, "B"), (3, "C")],
            )
            cutoff = self.now - timedelta(days=30)
            conn.executemany(
                "INSERT INTO checks (monitor_id, status, checked_at) VALUES (?, ?, ?)",
                [
                    (1, "down", (cutoff - timedelta(seconds=1)).isoformat()),
                    (1, "up", cutoff.isoformat()),
                    (1, "down", (cutoff + timedelta(seconds=1)).isoformat()),
                    (1, "up", self.now.isoformat()),
                    (2, "up", (cutoff - timedelta(days=1)).isoformat()),
                ],
            )
        database.init_db()

    def assert_uptime(self, expected):
        dashboard = database.list_monitors()
        self.assertEqual(
            {m["id"]: (m["uptime_since_created"], m["uptime_30d"]) for m in dashboard}, expected
        )
        self.assertEqual(
            {m["id"]: m["uptime_30d"] for m in database.list_status_wall_monitors()},
            {key: pair[1] for key, pair in expected.items()},
        )

    def test_existing_history_and_exact_rolling_cutoff(self):
        database.init_db()
        self.assert_uptime({1: (50.0, 66.7), 2: (100.0, None), 3: (None, None)})
        database.datetime.now.return_value = self.now + timedelta(seconds=1)
        self.assert_uptime({1: (50.0, 50.0), 2: (100.0, None), 3: (None, None)})

    def test_writes_cleanup_restore_and_monitor_deletion(self):
        database.log_check_result(1, "down", 10, None)
        self.assert_uptime({1: (40.0, 50.0), 2: (100.0, None), 3: (None, None)})
        backup = database.export_backup()
        self.assertEqual(database.cleanup_old_checks(days=30), 2)
        self.assert_uptime({1: (50.0, 50.0), 2: (None, None), 3: (None, None)})
        database.import_backup(backup)
        self.assert_uptime({1: (50.0, 50.0), 2: (None, None), 3: (None, None)})
        database.delete_monitor(1)
        with closing(database.get_db()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM check_counts_daily").fetchone()[0], 0)

    def test_logs_respect_each_limit_time_window_and_tied_timestamps(self):
        database.log_check_result(1, "down", 10, "first")
        database.log_check_result(1, "up", 11, "second")
        database.log_check_result(2, "up", 12, "other")
        logs = database.get_recent_logs_for_monitors([1, 2, 1, 3], limit=2)
        self.assertEqual([row["error_msg"] for row in logs[1]], ["second", "first"])
        self.assertEqual([row["error_msg"] for row in logs[2]], ["other"])
        self.assertEqual(logs[3], [])
        self.assertEqual(database.get_recent_logs_for_monitors([1], limit=0), {1: []})
