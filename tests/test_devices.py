import json
import socket
import subprocess
import tempfile
import threading
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

import database
import keepup_devices as devices
import main


class DeviceTests(unittest.TestCase):
    def setUp(self):
        cache = patch.object(devices, "_cache", OrderedDict())
        cache.start()
        self.addCleanup(cache.stop)

    def test_only_complete_local_addresses_appear_once(self):
        records = [
            "IP address HW type Flags HW address Mask Device",
            "192.168.1.10 0x1 0x2 aa:bb:cc:dd:ee:ff * eth0",
            "192.168.1.2 0x1 0x6 aa:bb:cc:dd:ee:ff * eth0",
            "192.168.1.3 0x1 0x0 00:00:00:00:00:00 * eth0",
            "127.0.0.1 0x1 0x2 aa:bb:cc:dd:ee:ff * lo",
            "8.8.8.8 0x1 0x2 aa:bb:cc:dd:ee:ff * eth0",
        ]
        self.assertEqual(devices._arp_addresses(records * 2), ["192.168.1.2", "192.168.1.10"])
        records = [
            "? (10.0.0.2) at aa:bb:cc:dd:ee:ff on en0 ifscope [ethernet]",
            "? (10.0.0.3) at (incomplete) on en0 ifscope [ethernet]",
            "? (10.0.0.255) at ff:ff:ff:ff:ff:ff on en0 ifscope [ethernet]",
            "? (224.0.0.251) at 1:0:5e:0:0:fb on en0 ifscope permanent [ethernet]",
        ]
        self.assertEqual(devices._arp_addresses(records, macos=True), ["10.0.0.2"])

    def test_suggestions_work_with_only_configured_hosts(self):
        monitor = dict(id=1, name="Speicher", type="tcp", target="nas.lan:22", parent_id=None)
        with patch.object(devices, "local_neighbors", return_value=[]), \
                patch.object(socket, "gethostbyaddr") as lookup:
            self.assertEqual(devices.device_options([monitor])["devices"], [
                {"host": "nas.lan", "dns_name": "nas.lan", "names": ["Speicher"]},
            ])
            lookup.assert_not_called()

    def test_hosts_cover_combined_tcp_and_malformed_targets(self):
        self.assertEqual(devices.monitor_hosts(dict(type="tcp", target="[fd00::7]:22")), ["fd00::7"])
        self.assertEqual(devices.monitor_hosts(dict(type="tcp", target="broken")), [])
        self.assertEqual(devices.monitor_hosts(dict(type="http", target="https://[bad")), [])
        self.assertEqual(devices.monitor_hosts(dict(
            type="http", target="https://user:pass@NAS.local:8443/path", ping_enabled=1, ping_target="10.0.0.4"
        )), ["10.0.0.4", "nas.local"])

    def test_delayed_dns_updates_cards_without_waiting(self):
        resume = threading.Event()
        refreshed = threading.Event()

        def resolve(ip):
            resume.wait(2)
            return "router.lan.", [], [ip]

        monitor = dict(type="ping", target="10.0.0.1")
        with patch.object(socket, "gethostbyaddr", side_effect=resolve) as lookup:
            try:
                self.assertEqual(devices.monitor_dns_name(monitor, refreshed.set), "")
                self.assertEqual(devices.monitor_dns_name(monitor), "")
            finally:
                resume.set()
            self.assertTrue(refreshed.wait(2))
            self.assertEqual(devices.monitor_dns_name(monitor), "router.lan")
            lookup.assert_called_once_with("10.0.0.1")

    def test_missing_dns_is_cached_and_retried(self):
        with patch.object(devices, "_local_name", return_value=""), \
                patch.object(devices, "local_neighbors", return_value=["10.0.0.1"]), \
                patch.object(socket, "gethostbyaddr", side_effect=[socket.herror(), ("nas.lan", [], [])]) as lookup:
            for _ in range(2):
                result = devices.device_options([])
                self.assertEqual(result["devices"], [{"host": "10.0.0.1", "dns_name": "", "names": []}])
            self.assertEqual(lookup.call_count, 1)
            started, query = devices._cache["10.0.0.1"]
            devices._cache["10.0.0.1"] = (started - 121, query)
            self.assertEqual(devices.device_options([])["devices"][0]["dns_name"], "nas.lan")

    def test_device_list_tracks_slow_names_and_prioritizes_new_hosts(self):
        slow = devices.Future()
        fast = devices.Future()
        fast.set_result("router.lan")
        monitor = dict(id=1, name="Router", type="ping", target="10.0.0.1", parent_id=None)
        with patch.object(devices, "local_neighbors", return_value=["10.0.0.2"]), \
                patch.object(devices, "_lookup", side_effect=lambda host, **kw: slow if host.endswith("2") else fast) as lookup:
            data = devices.device_options([monitor])
            self.assertEqual(lookup.call_args_list[0].args[0], "10.0.0.2")
            self.assertEqual(data["pending_hosts"], ["10.0.0.2"])
            slow.set_result("drucker.local")
            data = devices.device_options([monitor])
            self.assertEqual(data["pending_hosts"], [])
            self.assertEqual(data["devices"][0]["dns_name"], "drucker.local")

    def test_manual_refresh_retries_only_missing_names(self):
        with patch.object(devices, "local_neighbors", return_value=["10.0.0.1"]), \
                patch.object(devices, "_reverse_dns", side_effect=["", "nas.lan"]) as lookup:
            devices.device_options([])
            for name in ("", "nas.lan", "nas.lan"):
                result = devices.device_options([], retry_missing=True)
                self.assertEqual(result["devices"][0]["dns_name"], name)
                started, query = devices._cache["10.0.0.1"]
                devices._cache["10.0.0.1"] = (started - 6, query)
            self.assertEqual(lookup.call_count, 2)

    def test_avahi_fallback_only_for_private_ips_with_matching_answer(self):
        with patch.object(devices.sys, "platform", "linux"), \
                patch.object(Path, "is_file", return_value=True), \
                patch.object(socket, "gethostbyaddr", side_effect=socket.herror()), \
                patch.object(subprocess, "run") as run:
            self.assertEqual(devices._reverse_dns("8.8.8.8"), "")
            run.assert_not_called()
            run.return_value.stdout = b"10.0.0.2\tdrucker.local.\n"
            self.assertEqual(devices._reverse_dns("10.0.0.2"), "drucker.local")
            self.assertEqual(devices._reverse_dns("10.0.0.3"), "")
            run.side_effect = subprocess.TimeoutExpired("avahi-resolve-address", 1.5)
            self.assertEqual(devices._reverse_dns("10.0.0.3"), "")

    def test_alias_used_when_resolver_returns_numeric_name(self):
        with patch.object(socket, "gethostbyaddr", return_value=("10.0.0.2", ["nas.home."], [])):
            self.assertEqual(devices._reverse_dns("10.0.0.2"), "nas.home")

    def test_suggestions_and_secondary_names_do_not_change_settings(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(database, "DATABASE_URL", Path(tmp) / "test.db"), \
                patch.object(devices, "local_neighbors", return_value=["10.0.0.1", "10.0.0.2"]), \
                patch.object(socket, "gethostbyaddr", side_effect=lambda ip: (
                    "router.lan" if ip.endswith(".1") else "printer.lan", [], [ip]
                )) as lookup:
            database.init_db()
            for name, kind, target in [("Gateway", "ping", "10.0.0.1"), ("SSH", "tcp", "10.0.0.1:22")]:
                database.create_monitor(name, "", kind, target, False, "or", "", "GET", 0, 60, 5)
            response = main.suggested_devices()
            data = json.loads(response.body)
            self.assertFalse(data["pending"])
            self.assertEqual(data["devices"], [
                {"host": "10.0.0.2", "dns_name": "printer.lan", "names": []},
                {"host": "10.0.0.1", "dns_name": "router.lan", "names": ["Gateway", "SSH"]},
            ])
            self.assertEqual(data["monitors"][0]["dns_name"], "router.lan")
            self.assertEqual(main.build_dashboard_cards_payload()["monitors"][0]["dns_name"], "router.lan")
            with patch.object(main, "_status_wall_cache", {}):
                self.assertEqual(main.build_status_wall_payload()["monitors"][0]["dns_name"], "router.lan")
            self.assertEqual(database.list_device_monitors()[0]["name"], "Gateway")
            self.assertEqual(lookup.call_count, 2)
