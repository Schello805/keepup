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


def _valid_name(name: str) -> str:
    name = name.rstrip(".")
    if not re.fullmatch(r"\w[\w.-]{0,252}", name):
        return ""
    try:
        ip_address(name)
    except ValueError:
        return name
    return ""


def _local_name(address: str) -> str:
    """Ask the local Avahi daemon when Linux's system resolver lacks a name."""
    ip = ip_address(address)
    if not (sys.platform.startswith("linux") and ip.is_private and not ip.is_loopback
            and not ip.is_unspecified and not ip.is_reserved and not ip.is_multicast):
        return ""
    command = "/usr/bin/avahi-resolve-address"
    if not Path(command).is_file():
        return ""
    try:
        result = subprocess.run([command, address], capture_output=True, timeout=1.5, check=True)
        fields = result.stdout.decode(errors="replace").strip().split()
        if len(fields) == 2 and fields[0] == address:
            return _valid_name(fields[1])
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _reverse_dns(address: str) -> str:
    try:
        name, aliases, _ = socket.gethostbyaddr(address)
        for candidate in (name, *aliases):
            valid = _valid_name(candidate)
            if valid:
                return valid
    except (OSError, ValueError, OverflowError):
        pass
    return _local_name(address)


# Never wait for the OS resolver on the dashboard or in a monitor check.
_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="keepup-dns")
_lock = threading.Lock()
_cache: OrderedDict[str, tuple[float, Future]] = OrderedDict()


def _lookup(host: str, *, retry_missing: bool = False) -> Optional[Future]:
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
            missing_ttl = 5 if retry_missing else 120
            if not future.done() or now - started < (900 if future.result() else missing_ttl):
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


def device_options(monitors: list[dict], *, retry_missing: bool = False) -> dict:
    by_host = {}
    for monitor in monitors:
        for host in monitor_hosts(monitor):
            by_host.setdefault(host, []).append(monitor["name"])
    for address in local_neighbors():
        by_host.setdefault(address, [])

    # Give new devices priority over known monitors on a cold DNS cache.
    queries = {
        host: _lookup(host, retry_missing=retry_missing)
        for host in sorted(by_host, key=lambda key: bool(by_host[key]))
    }
    wait([item for item in queries.values() if item], timeout=0.25)
    devices = []
    pending_hosts = []
    for host, query in queries.items():
        if query and query.done():
            dns = query.result()
        else:
            pending_hosts.append(host)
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
        "pending": bool(pending_hosts),
        "pending_hosts": pending_hosts,
    }
