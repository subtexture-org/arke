"""arke.tailnet — the one reader of the local tailscale daemon.

`status()` runs `tailscale status --json`; `peers()` turns that document into a
plain list. Discovery (render nodes found by tag) and gen (generation servers found
by hostname prefix or tag) both filter that list; neither parses the document itself.

The binary is `tailscale_bin` in config. Unset, the older keys
`render_discovery.tailscale.bin` and `gen.tailscale_bin` are honoured, and failing
those `tailscale` is found on PATH.
"""
from __future__ import annotations

import json
import subprocess

from . import config

_STATUS_TIMEOUT_S = 10.0


def binary() -> str:
    return str(config.get("tailscale_bin")
               or config.get("render_discovery", "tailscale", "bin")
               or config.get("gen", "tailscale_bin")
               or "tailscale")


def status() -> dict:
    """The parsed `tailscale status --json` document. Raises on any failure."""
    cmd = [binary(), "status", "--json"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=_STATUS_TIMEOUT_S)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip()[:200]
                           or f"{cmd[0]} exited {out.returncode}")
    return json.loads(out.stdout)


def peers(status: dict) -> list[dict]:
    """Every peer with an IPv4 tailnet address, as
    {host, ipv4, tags, online, handshake}, one entry per hostname.

    Two peers can share a hostname: a recreated container joins as a new node under
    the old name while the old entry lingers offline. The online one wins; between
    two online ones, the later handshake. An offline peer never displaces anything.
    `host` is the name the node chose for itself, falling back to the first DNS label
    and then the address."""
    found: dict[str, dict] = {}
    for peer in (status.get("Peer") or {}).values():
        ips = [ip for ip in (peer.get("TailscaleIPs") or []) if ":" not in ip]
        if not ips:
            continue
        host = str(peer.get("HostName") or "").strip() \
            or str(peer.get("DNSName") or "").split(".")[0] or ips[0]
        online = bool(peer.get("Online"))
        handshake = str(peer.get("LastHandshake") or "")
        prev = found.get(host)
        if prev is not None:
            if not online:
                continue
            if prev["online"] and handshake <= prev["handshake"]:
                continue
        found[host] = {"host": host, "ipv4": ips[0], "tags": list(peer.get("Tags") or []),
                       "online": online, "handshake": handshake}
    return list(found.values())
