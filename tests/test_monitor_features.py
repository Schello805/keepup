import asyncio
import socket
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import database as db
import keepup_migrations
import monitor
from keepup_targets import parse_tcp_target


def config(name, parent=None):
    return dict(name=name, category="Server", monitor_type="tcp", target="nas.local:22",
                ping_enabled=False, ping_mode="or", ping_target="", http_method="GET",
                retry_count=0, interval=60, timeout=3, parent_id=parent)


class DependencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = patch.object(db, "DATABASE_URL", Path(tmp.name) / "keepup.db")
        path.start()
        self.addCleanup(path.stop)
        db.init_db()
        db.update_settings({"down_failures_threshold": 1})
        self.router = db.create_monitor(**config("Router"))
        self.nas = db.create_monitor(**config("NAS", self.router))
        self.web = db.create_monitor(**config("Web", self.nas))
        for mid in [self.router, self.nas, self.web]:
            self.check(mid, "up")

    def check(self, mid, status):
        return db.log_check_result(mid, status, 5, None)

    def test_descendants_keep_incidents_without_unpaired_recovery(self):
        root = self.check(self.router, "down")
        self.assertTrue(root["notify"])
        self.assertEqual(root["dependent_count"], 2)
        self.assertIn("2 abhängige Monitore", monitor.build_notification_message({}, db.get_monitor(self.router), root)[1])
        result = self.check(self.web, "down")
        self.assertTrue(result["status_changed"])
        self.assertFalse(result["notify"])
        self.assertEqual(len(db.list_incidents(self.web, "open")), 1)
        self.check(self.router, "up")
        self.assertFalse(self.check(self.web, "up")["notify"])
        self.assertEqual(len(db.list_incidents(self.web, "closed")), 1)

    def test_deferred_failure_notified_once_after_restart_and_parent_recovery(self):
        self.check(self.router, "down")
        self.assertFalse(self.check(self.nas, "down")["notify"])
        db.init_db()
        self.assertFalse(self.check(self.nas, "down")["notify"])
        self.check(self.router, "up")
        self.assertTrue(self.check(self.nas, "down")["notify"])
        self.assertFalse(self.check(self.nas, "down")["notify"])
        self.assertTrue(self.check(self.nas, "up")["notify"])

    def test_batch_filters_child_even_if_parent_failed_later(self):
        items = [(db.get_monitor(mid), self.check(mid, "down")) for mid in (self.web, self.router)]
        self.assertEqual(db.filter_notification_batch(items), items[1:])
        self.assertFalse(self.check(self.web, "up")["notify"])

    def test_new_child_first_checked_during_outage_has_no_spurious_recovery(self):
        self.check(self.router, "down")
        child = db.create_monitor(**config("New", self.router))
        self.assertFalse(self.check(child, "down")["notify"])
        self.check(self.router, "up")
        self.assertFalse(self.check(child, "up")["notify"])

    def test_confirmation_threshold_and_pending_recovery(self):
        db.update_settings({"down_failures_threshold": 2, "up_successes_threshold": 2})
        self.check(self.router, "down")
        self.assertFalse(self.check(self.web, "down")["notify"])
        self.assertTrue(self.check(self.router, "down")["notify"])
        self.assertFalse(self.check(self.web, "down")["notify"])
        self.check(self.router, "up")
        self.assertFalse(self.check(self.web, "down")["notify"])
        self.check(self.router, "up")
        self.assertFalse(self.check(self.web, "up")["notify"])
        self.assertFalse(self.check(self.web, "up")["notify"])

    def test_paused_parent_does_not_block_and_deleted_parent_is_unlinked(self):
        self.check(self.router, "down")
        db.set_monitor_enabled(self.router, False)
        self.assertTrue(self.check(self.nas, "down")["notify"])
        db.delete_monitor(self.router)
        self.assertIsNone(db.get_monitor(self.nas)["parent_id"])
        self.assertEqual(db.get_monitor(self.web)["parent_id"], self.nas)

    def test_invalid_parent_rolls_back_edits_and_imports(self):
        for parent in (self.router, self.web, 999):
            with self.assertRaises(ValueError):
                db.update_monitor(self.router, **config("Invalid", parent))
            self.assertEqual(db.get_monitor(self.router)["name"], "Router")
        backup = db.export_backup()
        backup["monitors"].reverse()
        db.import_backup(backup)
        self.assertEqual(db.get_monitor(self.web)["parent_id"], self.nas)
        self.assertEqual(db.get_monitor(self.web)["type"], "tcp")
        backup["monitors"][-1]["parent_id"] = self.web
        with self.assertRaises(ValueError):
            db.import_backup(backup)
        self.assertIsNone(db.get_monitor(self.router)["parent_id"])

    def test_upgrade_preserves_monitor_history_groups_incidents_and_ids(self):
        with patch.object(db, "DATABASE_URL", db.DATABASE_URL.with_name("old.db")):
            with patch.object(keepup_migrations, "MIGRATIONS", keepup_migrations.MIGRATIONS[:2]):
                db.init_db()
            with closing(db.get_db()) as conn, conn:
                conn.execute("INSERT INTO monitors(id,name,type,target) VALUES (9,'Old','ping','localhost')")
                conn.execute("INSERT INTO monitor_categories VALUES (9,'LAN',0)")
                conn.execute("INSERT INTO checks(id,monitor_id,status) VALUES (7,9,'down')")
                conn.execute("INSERT INTO incidents(monitor_id,started_at,start_check_id) VALUES (9,?,7)", (db.utc_now(),))
                conn.execute("INSERT INTO monitors(id,name,type,target) VALUES (15,'Deleted','ping','localhost')")
                conn.execute("DELETE FROM monitors WHERE id=15")
            db.init_db()
            self.assertEqual(db.get_monitor(9)["categories"], ["LAN"])
            self.assertEqual(db.get_recent_logs(9)[0]["id"], 7)
            self.assertEqual(len(db.list_incidents(9)), 1)
            self.assertEqual(db.list_monitors()[0]["uptime_since_created"], 0)
            self.assertGreater(db.create_monitor(**config("TCP", 9)), 15)


class TcpTests(unittest.IsolatedAsyncioTestCase):
    def test_tcp_targets(self):
        self.assertEqual(parse_tcp_target("[::1]:443"), ("::1", 443))
        self.assertEqual(parse_tcp_target("nas.local:22"), ("nas.local", 22))
        for target in ["host", ":22", "nas:0", "nas:65536", "host:1-3", "http://host:80", "::1:22", "host:22/path"]:
            with self.subTest(target=target), self.assertRaises(ValueError):
                parse_tcp_target(target)

    async def test_success_closes_socket_and_records_status(self):
        writer = Mock(wait_closed=AsyncMock())
        target = dict(config("NAS"), id=1, type="tcp")
        with (
            patch("monitor.get_monitor", return_value=target),
            patch("monitor.asyncio.open_connection", AsyncMock(return_value=(None, writer))) as connect,
            patch("monitor.log_check_result", return_value={"notify": False, "status_changed": False}) as log,
        ):
            await monitor.execute_monitor_check(1)
        connect.assert_awaited_once_with("nas.local", 22)
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
        self.assertEqual(log.call_args.args[:2], (1, "up"))

    async def test_tcp_failures(self):
        for exc, category in [(socket.gaierror(), "dns"), (ConnectionRefusedError(), "refused"),
                              (asyncio.TimeoutError(), "timeout"), (OSError(), "network")]:
            with patch("monitor.asyncio.open_connection", AsyncMock(side_effect=exc)):
                result = await monitor.check_tcp_target_raw(config("NAS"))
            self.assertEqual((result[0], result[3]), ("down", category))
