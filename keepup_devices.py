"""Device suggestions from existing monitors and the server's passive ARP cache."""

from __future__ import annotations

import re
import socket
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, wait
from ipaddress import ip_address
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from keepup_targets import parse_tcp_target


def _arp_addresses(lines, *, macos=False):
    addresses = set()
    for line in lines:
        fields = line.split()
        try:
            if macos:
                if len(fields) < 4 or fields[2] != "at":
                    continue
                address = ip_address(fields[1].strip("()"))
            else:
                if len(fields) < 6 or not int(fields[2], 16) & 2:
                    continue
                address = ip_address(fields[0])
        except ValueError:
            continue
        if fields[3].lower() in {"(incomplete)", "ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"}:
            continue
        if (address.version == 4 and address.is_private and not address.is_loopback
                and not address.is_reserved and not address.is_unspecified):
            addresses.add(address)
    return [str(address) for address in sorted(addresses)[:256]]


def local_neighbors() -> list[str]:
    try:
        if sys.platform == "darwin":
            result = subprocess.run(
                ["/usr/sbin/arp", "-an"], capture_output=True, timeout=1, check=True
            )
            return _arp_addresses(result.stdout.decode(errors="replace").splitlines(), macos=True)
        with Path("/proc/net/arp").open(errors="replace") as table:
            return _arp_addresses(table)
    except (OSError, subprocess.SubprocessError):
        return []


def monitor_hosts(monitor: dict) -> list[str]:
    target = str(monitor.get("target") or "").strip()
    hosts = []
    if monitor.get("ping_enabled") and monitor.get("ping_target"):
        hosts.append(monitor["ping_target"].strip())
    try:
        if monitor.get("type") == "tcp":
            hosts.append(parse_tcp_target(target)[0])
        elif monitor.get("type") == "ping":
            hosts.append(target)
        else:
            hosts.append(urlsplit(target if "://" in target else "//" + target).hostname or "")
    except ValueError:
        pass

    result = []
    for host in hosts:
        try:
            host = str(ip_address(host.strip("[]")))
        except ValueError:
            host = host.lower().rstrip(".")
            if not re.fullmatch(r"\w[\w.-]{0,252}", host):
                continue
        if host not in result:
            result.append(host)
    return result


def _reverse_dns(address: str) -> str:
    try:
        name = socket.gethostbyaddr(address)[0].rstrip(".")
    except (OSError, ValueError, OverflowError):
        return ""
    return name if name != address and re.fullmatch(r"\w[\w.-]{0,252}", name) else ""


# Never wait for the OS resolver on the dashboard or in a monitor check.
_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="keepup-dns")
_lock = threading.Lock()
_cache: OrderedDict[str, tuple[float, Future]] = OrderedDict()


def _lookup(host: str) -> Optional[Future]:
    try:
        ip_address(host)
    except ValueError:
        known = Future()
        known.set_result(host)
        return known

    with _lock:
        now = time.monotonic()
        if host in _cache:
            started, future = _cache[host]
            if not future.done() or now - started < (900 if future.result() else 120):
                _cache.move_to_end(host)
                return future
            del _cache[host]
        if len(_cache) >= 512:
            oldest = next((key for key, (_, item) in _cache.items() if item.done()), None)
            if oldest is None:
                return None
            del _cache[oldest]
        future = _workers.submit(_reverse_dns, host)
        _cache[host] = now, future
        return future


def monitor_dns_name(monitor: dict, on_resolved: Optional[Callable] = None) -> str:
    for host in monitor_hosts(monitor):
        future = _lookup(host)
        if not future:
            continue
        if not future.done():
            if on_resolved:
                future.add_done_callback(lambda item: on_resolved() if item.result() else None)
        elif future.result():
            return future.result()
    return ""


def device_options(monitors: list[dict]) -> dict:
    by_host = {}
    for monitor in monitors:
        for host in monitor_hosts(monitor):
            by_host.setdefault(host, []).append(monitor["name"])
    for address in local_neighbors():
        by_host.setdefault(address, [])

    queries = {host: _lookup(host) for host in by_host}
    wait([item for item in queries.values() if item], timeout=0.25)
    devices = []
    pending = False
    for host, query in queries.items():
        if query and query.done():
            dns = query.result()
        else:
            pending = True
            dns = ""
        names = by_host[host] or by_host.get(dns.lower(), [])
        devices.append({"host": host, "dns_name": dns, "names": names})
    devices.sort(key=lambda device: bool(device["names"]))
    return {
        "devices": devices,
        "monitors": [
            {"id": m["id"], "name": m["name"], "parent_id": m["parent_id"],
             "target": m["target"], "dns_name": monitor_dns_name(m)}
            for m in monitors
        ],
        "pending": pending,
    }
