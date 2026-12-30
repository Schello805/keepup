import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main


class DashboardCacheTests(unittest.TestCase):
    def tearDown(self):
        with main._dashboard_cards_cache_lock:
            main._dashboard_cards_cache["html"] = None
            main._dashboard_cards_cache["expires_at"] = 0.0
            main._dashboard_cards_cache["generation"] = 0
        with main._dashboard_snapshot_cache_lock:
            main._dashboard_snapshot_cache.update(version=0, expires_at=0.0, payload=None)
        with main._status_wall_cache_lock:
            main._status_wall_cache.update(version=0, expires_at=0.0, payload=None)
        main.invalidate_monitor_detail_cache()

    def test_stale_existing_cards_do_not_need_immediate_rebuild(self):
        with main._dashboard_cards_cache_lock:
            main._dashboard_cards_cache["html"] = "<section>cached</section>"
            main._dashboard_cards_cache["expires_at"] = 9999999999.0

        main.mark_dashboard_cards_cache_stale()

        self.assertEqual(main.peek_dashboard_cards_html(), "<section>cached</section>")
        self.assertFalse(main.dashboard_cards_cache_needs_immediate_rebuild())
        self.assertTrue(main.dashboard_cards_cache_is_stale())

    def test_empty_cards_cache_needs_immediate_rebuild(self):
        main.invalidate_dashboard_cards_cache()

        self.assertIsNone(main.peek_dashboard_cards_html())
        self.assertTrue(main.dashboard_cards_cache_needs_immediate_rebuild())

    def test_live_cards_waits_for_stale_cache_refresh(self):
        with main._dashboard_cards_cache_lock:
            main._dashboard_cards_cache["html"] = "<section>stale</section>"
            main._dashboard_cards_cache["expires_at"] = 0.0

        async def refresh_cache(force=False):
            with main._dashboard_cards_cache_lock:
                main._dashboard_cards_cache["html"] = "<section>fresh</section>"
                main._dashboard_cards_cache["expires_at"] = 9999999999.0

        with (
            patch.object(main, "wait_for_dashboard_cards_cache_refresh", side_effect=refresh_cache) as refresh,
            patch.object(main, "get_settings", return_value={"refresh_interval": 30}),
        ):
            response = main.asyncio.run(main.live_cards_partial(None))

        refresh.assert_awaited_once_with(force=False)
        self.assertIn("fresh", response.body.decode())

    def test_completed_monitor_job_marks_cards_cache_stale(self):
        with main._dashboard_cards_cache_lock:
            main._dashboard_cards_cache["html"] = "<section>cached</section>"
            main._dashboard_cards_cache["expires_at"] = 9999999999.0

        main.handle_scheduler_job_executed(
            SimpleNamespace(job_id="monitor-7", retval={"status_changed": True})
        )

        self.assertTrue(main.dashboard_cards_cache_is_stale())

    def test_non_monitor_job_keeps_cards_cache_fresh(self):
        with main._dashboard_cards_cache_lock:
            main._dashboard_cards_cache["html"] = "<section>cached</section>"
            main._dashboard_cards_cache["expires_at"] = 9999999999.0

        main.handle_scheduler_job_executed(SimpleNamespace(job_id="db-cleanup", retval=None))

        self.assertFalse(main.dashboard_cards_cache_is_stale())

    def test_unchanged_monitor_status_keeps_cards_cache_fresh(self):
        with main._dashboard_cards_cache_lock:
            main._dashboard_cards_cache["html"] = "<section>cached</section>"
            main._dashboard_cards_cache["expires_at"] = 9999999999.0

        main.handle_scheduler_job_executed(
            SimpleNamespace(job_id="monitor-7", retval={"status_changed": False})
        )

        self.assertFalse(main.dashboard_cards_cache_is_stale())

    def test_invalidation_during_render_cannot_publish_old_cards(self):
        with main._dashboard_cards_cache_lock:
            main._dashboard_cards_cache["html"] = "<section>previous</section>"
            main._dashboard_cards_cache["expires_at"] = 0.0

        def build_payload_and_invalidate():
            main.mark_dashboard_cards_cache_stale()
            return {"monitors": [], "settings": {}}

        with (
            patch.object(main, "build_dashboard_cards_payload", side_effect=build_payload_and_invalidate),
            patch.object(main, "render_template_content", return_value="<section>outdated</section>"),
        ):
            result = main.get_dashboard_cards_html(force_refresh=True)

        self.assertEqual(result, "<section>previous</section>")
        self.assertEqual(main.peek_dashboard_cards_html(), "<section>previous</section>")
        self.assertTrue(main.dashboard_cards_cache_is_stale())

    def test_cache_invalidation_advances_snapshot_version(self):
        before = main.get_dashboard_snapshot_version()

        main.mark_dashboard_cards_cache_stale()

        self.assertGreater(main.get_dashboard_snapshot_version(), before)

    def test_monitor_cards_keep_empty_rows_and_show_zero_measurements(self):
        basic = dict(id=1, name="Router", type="ping", target="10.0.0.1", display_status="unknown",
                     history=[], last_response_time=None, uptime_percentage=None, interval=60)
        full = dict(basic, id=2, name="Web", type="http", target="https://10.0.0.2",
                    parent_name="Router", dns_name="web.lan", categories=["LAN", "Web"],
                    ping_enabled=True, ping_target="10.0.0.2", last_response_time=0,
                    uptime_percentage=0.0, history=["down"])
        html = main.render_template_content("index.html", {"partial": "cards-inner", "monitors": [basic, full]})
        for field in ("category-chips-container", "data-card-parent", "data-card-target",
                      "data-card-dns", "data-card-ping", "js-monitor-toggle"):
            self.assertEqual(html.count(field), 2)
        self.assertIn("DNS · web.lan", html)
        self.assertIn("0 ms", html)
        self.assertIn("0.0%", html)
        self.assertNotIn("-%", html)
        self.assertNotIn("Noch keine Historie", html)

    def test_ping_history_has_a_column_and_colored_bar_for_each_check(self):
        history = ["up"] * (main.HISTORY_LIMIT - 2) + ["down", "unknown"]
        monitor = dict(id=1, name="Router", type="ping", target="10.0.0.1",
                       display_status="up", history=history, interval=60)
        html = main.render_template_content("index.html", {
            "settings": {"refresh_interval": 30}, "summary": {"categories": []},
            "active_page": "dashboard",
        })
        self.assertIn(f"grid-template-columns: repeat({len(history)}, minmax(0, 1fr))", html)
        self.assertRegex(html, r'/static/keepup\.css\?v=[0-9a-f]{12}')
        cards = main.render_template_content("index.html", {"partial": "cards-inner", "monitors": [monitor]})
        bars = cards.split('<div class="check-history">', 1)[1].split('</div>', 1)[0]
        self.assertEqual(bars.count("uptime-bar"), len(history))
        self.assertEqual(bars.count("bg-emerald-400"), len(history) - 2)
        self.assertIn("bg-rose-400", bars)
        self.assertIn("bg-amber-400", bars)

    def test_dashboard_snapshot_renders_top_and_cards_from_same_context(self):
        context = {"summary": {"total": 2}, "monitors": [{"id": 1}, {"id": 2}]}

        def render(name, received):
            self.assertIs(received["summary"], context["summary"])
            self.assertIs(received["monitors"], context["monitors"])
            return received["partial"]

        with (
            patch.object(main, "build_dashboard_context", return_value=context),
            patch.object(main, "render_template_content", side_effect=render),
            patch.object(main, "build_status_wall_payload", return_value={"version": 1, "summary": {}, "monitors": []}),
        ):
            with main._dashboard_snapshot_cache_lock:
                main._dashboard_snapshot_cache.update(version=0, expires_at=0.0, payload=None)
            snapshot = main.build_dashboard_snapshot(SimpleNamespace())

        self.assertEqual(snapshot["top_html"], "top")
        self.assertEqual(snapshot["cards_html"], "cards")
        self.assertEqual(snapshot["summary"], {"total": 2})

    def test_status_wall_uses_confirmed_monitor_statuses(self):
        monitors = [
            {"id": 1, "name": "A", "target": "a", "category": "Web", "enabled": 1, "status": "up", "display_status": "up", "history": [], "last_response_time": 12, "last_checked_at": "now"},
            {"id": 2, "name": "B", "target": "b", "category": "Web", "enabled": 1, "status": "down", "display_status": "down", "history": [], "last_response_time": 30, "last_checked_at": "now"},
        ]
        with (
            patch.object(main, "list_status_wall_monitors", return_value=monitors),
            patch.object(main, "get_settings", return_value={"app_timezone": "UTC"}),
        ):
            payload = main.build_status_wall_payload()

        self.assertEqual(payload["summary"]["up"], 1)
        self.assertEqual(payload["summary"]["down"], 1)
        self.assertEqual([item["status"] for item in payload["monitors"]], ["up", "down"])

    def test_cold_dashboard_snapshot_returns_retry_response_immediately(self):
        request = SimpleNamespace()
        with patch.object(main, "ensure_dashboard_snapshot_refresh", new=AsyncMock()) as refresh:
            response = main.asyncio.run(main.dashboard_snapshot(request))

        self.assertEqual(response.status_code, 202)
        self.assertIn('"ready":false', response.body.decode())
        refresh.assert_awaited_once_with(request)

    def test_dashboard_starts_only_snapshot_refresh(self):
        request = SimpleNamespace()
        context = {"summary": {}, "settings": {}}
        with (
            patch.object(main, "build_dashboard_shell_context", return_value=context),
            patch.object(main, "ensure_dashboard_snapshot_refresh", new=AsyncMock()) as snapshot_refresh,
            patch.object(main, "ensure_dashboard_cards_cache_refresh", new=AsyncMock()) as cards_refresh,
            patch.object(main, "render_template", return_value="dashboard"),
        ):
            response = main.asyncio.run(main.dashboard(request))

        self.assertEqual(response, "dashboard")
        snapshot_refresh.assert_awaited_once_with(request)
        cards_refresh.assert_not_awaited()

    def test_cached_dashboard_shell_avoids_database_summaries_and_git_commands(self):
        request = SimpleNamespace(query_params={})
        snapshot = {
            "summary": {"total": 2, "up": 1, "down": 1, "unknown": 0, "paused": 0, "categories": []}
        }
        with (
            patch.object(main, "get_settings", return_value={"app_timezone": "UTC"}),
            patch.object(main, "peek_dashboard_snapshot", return_value=snapshot),
            patch.object(main, "_changelog_cache", {"items": []}),
            patch.object(main, "get_monitor_summary") as monitor_summary,
            patch.object(main, "get_monitor_group_summary") as group_summary,
            patch.object(main, "get_changelog_items") as changelog,
            patch.object(main, "get_app_version_display") as app_version,
            patch.object(main, "get_toast", return_value=None),
        ):
            context = main.build_dashboard_shell_context(request, cached_only=True)

        self.assertEqual(context["summary"]["down"], 1)
        monitor_summary.assert_not_called()
        group_summary.assert_not_called()
        changelog.assert_not_called()
        app_version.assert_not_called()

    def test_cold_status_wall_builds_payload_immediately(self):
        request = SimpleNamespace()
        payload = {"version": 0, "summary": {"total": 1}, "monitors": [{"id": 7}]}

        def build_payload():
            with main._status_wall_cache_lock:
                main._status_wall_cache.update(version=0, expires_at=9999999999.0, payload=payload)
            return payload

        with patch.object(main, "build_status_wall_payload", side_effect=build_payload) as build:
            response = main.asyncio.run(main.status_wall_snapshot(request))

        self.assertEqual(response.status_code, 200)
        self.assertIn('"id":7', response.body.decode())
        build.assert_called_once_with()

    def test_favicon_redirects_to_logo(self):
        response = main.asyncio.run(main.favicon())

        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "/static/logo.png")

    def test_monitor_detail_html_is_served_from_server_cache(self):
        with (
            patch.object(main, "build_monitor_detail_context", return_value={"monitor": {"id": 7}}) as build,
            patch.object(main, "render_template_content", return_value="<section>cached detail</section>") as render,
        ):
            first = main.get_monitor_detail_html(SimpleNamespace(), 7)
            second = main.get_monitor_detail_html(SimpleNamespace(), 7)

        self.assertEqual(first, second)
        build.assert_called_once()
        render.assert_called_once()

    def test_monitor_detail_force_refresh_rebuilds_cache(self):
        with (
            patch.object(main, "build_monitor_detail_context", return_value={"monitor": {"id": 7}}) as build,
            patch.object(main, "render_template_content", side_effect=["first", "second"]),
        ):
            self.assertEqual(main.get_monitor_detail_html(SimpleNamespace(), 7), "first")
            self.assertEqual(main.get_monitor_detail_html(SimpleNamespace(), 7, force_refresh=True), "second")

        self.assertEqual(build.call_count, 2)

    def test_invalidated_detail_render_cannot_republish_stale_html(self):
        def render_and_invalidate(*_args, **_kwargs):
            main.invalidate_monitor_detail_cache(7)
            return "stale"

        with (
            patch.object(main, "build_monitor_detail_context", return_value={"monitor": {"id": 7}}),
            patch.object(main, "render_template_content", side_effect=render_and_invalidate),
        ):
            self.assertEqual(main.get_monitor_detail_html(SimpleNamespace(), 7), "stale")

        with main._monitor_detail_cache_lock:
            self.assertNotIn(7, main._monitor_detail_cache)

    def test_bulk_monitor_details_populate_server_cache(self):
        monitor = {"id": 7, "interval": 60, "enabled": 1, "status": "up"}
        with (
            patch.object(main, "get_settings", return_value={"app_timezone": "UTC"}),
            patch.object(main, "list_monitors", return_value=[monitor]),
            patch.object(main, "get_recent_logs_for_monitors", return_value={7: []}),
            patch.object(main, "render_template_content", return_value="bulk detail"),
        ):
            result = main.build_all_monitor_detail_html(SimpleNamespace())

        self.assertEqual(result, {"7": "bulk detail"})
        with main._monitor_detail_cache_lock:
            self.assertEqual(main._monitor_detail_cache[7]["html"], "bulk detail")


if __name__ == "__main__":
    unittest.main()
