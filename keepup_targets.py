"""Validation shared by the monitor editor, imports and TCP checks."""

from __future__ import annotations

import re
from ipaddress import IPv6Address


def parse_tcp_target(target: str) -> tuple[str, int]:
    host, sep, port = target.strip().rpartition(":")
    if not sep or not host or not port.isascii() or not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
        raise ValueError("Bitte Host und TCP-Port von 1 bis 65535 eingeben, z. B. nas.local:22.")
    if host.startswith("[") and host.endswith("]"):
        try:
            return str(IPv6Address(host[1:-1])), int(port)
        except ValueError:
            raise ValueError("Bitte eine gültige IPv6-Adresse eingeben, z. B. [::1]:443.") from None
    try:
        hostname = host.encode("idna").decode("ascii").removesuffix(".")
    except UnicodeError:
        raise ValueError("Ungültiger TCP-Hostname.") from None
    if len(hostname) > 253 or not all(
        re.fullmatch(r"[a-zA-Z0-9_](?:[a-zA-Z0-9_-]{0,61}[a-zA-Z0-9_])?", label)
        for label in hostname.split(".")
    ):
        raise ValueError("TCP-Ziel ohne URL-Schema oder Pfad eingeben, z. B. nas.local:22 oder [::1]:443.")
    return host, int(port)
