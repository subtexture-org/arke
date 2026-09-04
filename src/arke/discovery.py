"""arke.discovery — render servers that announce THEMSELVES.

WHY (Rob, 2026-09-02): every Salad node sat behind ONE public gateway hostname,
guarded by one org-wide API key — the same key that runs the billing. Anyone
holding it had the whole forge web UI, a writable /options, and /internal/sysinfo.
And because the gateway is a single door, Arke had to invent N names for it and
ask Salad's control plane how many machines were really behind them (see
arke.capacity) — the least-connections balancer could still stack two jobs on one
box, and every request lived under the gateway's 125s wall.

THE SHAPE NOW: each node joins the tailnet on boot (tailscaled in userspace mode,
inside the container — no /dev/net/tun needed) carrying a tag, and Arke finds it by
asking the LOCAL tailscale daemon who is online with that tag. Every node is its own
name with its own address — one name, one box, one lock, exactly the honest case
relay.py was designed around. No gateway, no public hostname, no wall, no
control-plane probe, and the render path is WireGuard end to end.

    render_discovery:
      tailscale:
        tag: "tag:forge"           # peers carrying this tag join the pool
        port: 8000                 # the node's allowlisting nginx (see deploy/salad)
        api_auth: "forge:<secret>" # forge --api-auth on the node; sent as Basic
        pool: true                 # discovered nodes are pool members (default true)
        max_batch: 3               # per-node cap; None = unlimited
        max_batch_by_tag:          # a slower class gets smaller jobs (optional)
          "tag:forge-laptop": 2
        refresh_seconds: 15
        bin: "tailscale"           # override if the CLI is not on PATH

A node is admitted only when it is BOTH online on the tailnet AND answering its
own /healthz (which the node's nginx only passes once forge itself answers) — so a
box that is still loading its model is discovered but not yet dispatched to.

DEGRADED IS NOT BROKEN, same law as capacity.py: `tailscale` missing, daemon
down, malformed JSON → keep the last good peer set and record the error; the
static render_servers in arke.yml are untouched by any of this. Renders never
wait on discovery — the dispatch path reads a cached dict.
"""
from __future__ import annotations

import base64
import json
import subprocess
import sys
import threading
import time as _time
import urllib.request

from . import config

_DEFAULT_REFRESH_S = 15.0
_STATUS_TIMEOUT_S = 10.0
_HEALTH_TIMEOUT_S = 8.0      # a busy forge answers /internal/ping late; 3s dropped healthy nodes
_HEALTH_STRIKES = 2          # consecutive misses before a ready node is taken out of the pool
# A peer set older than this is not evidence about the fleet any more.
_MAX_STALENESS_S = 180.0


def spec() -> dict | None:
    """`render_discovery.tailscale` from config, or None when discovery is off."""
    s = config.get("render_discovery", "tailscale", default=None)
    return dict(s) if isinstance(s, dict) and s else None


# name → {"url", "ip", "tags", "online", "ready", "error"}
_peers: dict[str, dict] = {}
_peers_at: float = 0.0
_last_error: str | None = None
_guard = threading.Lock()
_thread: threading.Thread | None = None
_thread_guard = threading.Lock()


def parse_peers(status: dict, *, tag: str, port: int) -> dict[str, dict]:
    """The tagged peers in one `tailscale status --json` document → {name: peer}.
    Pure, so it can be tested on a canned document. IPv4 preferred for the URL
    (a bare v6 literal needs brackets and Salad's stack is v4-first anyway).
    Hostname is the name; it is what the node chose for itself at `tailscale up`
    (forge-<SALAD_MACHINE_ID>), so it is unique and survives an IP change."""
    found: dict[str, dict] = {}
    for peer in (status.get("Peer") or {}).values():
        tags = list(peer.get("Tags") or [])
        if tag not in tags:
            continue
        ips = [ip for ip in (peer.get("TailscaleIPs") or []) if ":" not in ip]
        if not ips:
            continue
        name = str(peer.get("HostName") or "").strip() \
            or str(peer.get("DNSName") or "").split(".")[0] or ips[0]
        # ONE HOSTNAME, TWO PEERS (found live 2026-09-04): a recreated Salad container
        # joins as a NEW node with the same hostname (DNSName gets a -1/-2 suffix) and
        # the old, offline entry lingers until Tailscale reaps the ephemeral key.
        # Dict order put the stale one last, Arke kept its address, every render
        # went to a ghost. Prefer the online peer; among online ones, the newest
        # handshake. An offline peer never displaces anything.
        prev = found.get(name)
        if prev is not None:
            new_online = bool(peer.get("Online"))
            if not new_online:
                continue
            if prev["online"] and str(peer.get("LastHandshake") or "") <= prev.get("_hs", ""):
                continue
        found[name] = {
            "url": f"http://{ips[0]}:{port}",
            "ip": ips[0],
            "tags": tags,
            "online": bool(peer.get("Online")),
            "ready": False,
            "error": None,
            "_hs": str(peer.get("LastHandshake") or ""),
        }
    for p in found.values():
        p.pop("_hs", None)
    return found


def _status_json(s: dict) -> dict:
    cmd = [str(s.get("bin") or "tailscale"), "status", "--json"]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=_STATUS_TIMEOUT_S)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip()[:200]
                           or f"{cmd[0]} exited {out.returncode}")
    return json.loads(out.stdout)


def _healthy(url: str, hdrs: dict[str, str]) -> tuple[bool, str | None]:
    """Does the node's nginx say forge is answering? /healthz is proxied to forge's
    /internal/ping with the node's own API credential injected, so it is green only
    when the model process is actually up — not merely when the container is."""
    req = urllib.request.Request(url.rstrip("/") + "/healthz", method="GET")
    for k, v in hdrs.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=_HEALTH_TIMEOUT_S) as resp:
            return resp.status == 200, None
    except Exception as ex:                                   # noqa: BLE001
        return False, f"{type(ex).__name__}: {str(ex)[:80]}"


def refresh() -> None:
    """One discovery pass. Never raises (background thread)."""
    global _peers, _peers_at, _last_error
    s = spec()
    if not s:
        return
    try:
        status = _status_json(s)
        found = parse_peers(status, tag=str(s.get("tag") or "tag:forge"),
                            port=int(s.get("port") or 8000))
    except Exception as ex:                                   # noqa: BLE001
        _last_error = f"{type(ex).__name__}: {str(ex)[:160]}"
        print(f"arke-discovery PROBE-FAILED {_last_error} "
              f"(keeping {len(_peers)} peer(s) from {_time.time() - _peers_at:.0f}s ago)",
              file=sys.stderr)
        return
    g = _salad_groups_spec()
    if g is not None:
        class_tags = {str(t) for t in (g.get("tags") or {}).values()}
        mapping = group_map()
        global _groups_warned
        if not mapping and not _groups_warned:
            print("arke-discovery salad_groups: no machine→class map yet — class tags "
                  "stay as advertised (every node wears all of them)", file=sys.stderr)
            _groups_warned = True
        apply_group_tags(found, mapping, class_tags)
    hdrs = headers()
    with _guard:
        prev = {n: dict(p) for n, p in _peers.items()}
    for name, peer in found.items():
        if not peer["online"]:
            continue
        ok, err = _healthy(peer["url"], hdrs)
        was = prev.get(name) or {}
        if ok:
            peer["ready"], peer["error"], peer["strikes"] = True, None, 0
            continue
        # STRIKES (2026-09-04): a node in the middle of a batch answers /healthz late,
        # not never — one 3090 was dropped and re-added eleven times in twenty minutes
        # on 3-second timeouts while it was simply busy. One miss keeps yesterday's
        # verdict and notes it; a node is out only after _HEALTH_STRIKES in a row.
        strikes = int(was.get("strikes") or 0) + 1
        peer["strikes"] = strikes
        if was.get("ready") and strikes < _HEALTH_STRIKES:
            peer["ready"], peer["error"] = True, f"probe miss {strikes}/{_HEALTH_STRIKES}: {err}"
        else:
            peer["ready"], peer["error"] = False, err
    with _guard:
        before = {n for n, p in _peers.items() if p.get("ready")}
        _peers, _peers_at, _last_error = found, _time.time(), None
        after = {n for n, p in found.items() if p.get("ready")}
    for n in sorted(after - before):
        print(f"arke-discovery +{n} ready at {found[n]['url']} tags={found[n]['tags']}",
              file=sys.stderr)
    for n in sorted(before - after):
        why = found.get(n, {}).get("error") or ("offline" if n in found else "gone")
        print(f"arke-discovery -{n} ({why})", file=sys.stderr)


def servers() -> dict[str, str]:
    """Discovered backends that are READY right now → {name: url}. Empty when
    discovery is off, has never succeeded, or its last reading is too old."""
    with _guard:
        if not _peers or (_time.time() - _peers_at) > _MAX_STALENESS_S:
            return {}
        return {n: p["url"] for n, p in _peers.items() if p.get("ready")}


def is_discovered(name: str) -> bool:
    with _guard:
        return name in _peers


def headers() -> dict[str, str]:
    """What every request to a discovered node carries: the forge API credential
    (`api_auth: user:pass` → Authorization: Basic) plus any literal `headers:`.
    Built here so the secret lives ONCE in arke.yml, in plain user:pass form."""
    s = spec() or {}
    out: dict[str, str] = dict(s.get("headers") or {})
    creds = s.get("api_auth")
    if creds:
        token = base64.b64encode(str(creds).encode()).decode("ascii")
        out["Authorization"] = f"Basic {token}"
    return out


def tags_of(name: str) -> list[str]:
    """The tailnet tags a discovered node carries; [] for a static or unknown name."""
    with _guard:
        return list((_peers.get(name) or {}).get("tags") or [])


def max_batch_for(name: str) -> int | None:
    """Per-node image cap: the first `max_batch_by_tag` entry matching one of the
    node's tags wins, else the flat `max_batch`, else None (unlimited)."""
    s = spec() or {}
    with _guard:
        tags = list((_peers.get(name) or {}).get("tags") or [])
    by_tag = s.get("max_batch_by_tag") or {}
    for t in tags:
        if t in by_tag and by_tag[t] is not None:
            return int(by_tag[t])
    v = s.get("max_batch")
    return int(v) if v is not None else None


def pool_enabled() -> bool:
    s = spec() or {}
    return bool(s.get("pool", True))


def snapshot() -> dict:
    """What discovery currently believes, for /health and /servers."""
    now = _time.time()
    with _guard:
        peers = {n: {k: p[k] for k in ("url", "online", "ready", "tags", "error")}
                 for n, p in _peers.items()}
        age = round(now - _peers_at, 1) if _peers_at else None
    return {"peers": peers, "age_s": age,
            "stale": (age is None) or (age > _MAX_STALENESS_S),
            "error": _last_error}


def _loop() -> None:
    while True:
        s = spec()
        if not s:
            _time.sleep(_DEFAULT_REFRESH_S)
            continue
        refresh()
        _time.sleep(max(5.0, float(s.get("refresh_seconds", _DEFAULT_REFRESH_S))))


def start() -> None:
    """Begin discovering in the background. Idempotent; idles when unconfigured."""
    global _thread
    with _thread_guard:
        if _thread is not None and _thread.is_alive():
            return
        if not spec():
            print("arke-discovery: no render_discovery configured — static "
                  "render_servers only", file=sys.stderr)
        _thread = threading.Thread(target=_loop, name="arke-discovery", daemon=True)
        _thread.start()


# ── class tags from the Salad group a machine belongs to ─────────────────────
# WHY (2026-09-04): Tailscale makes a node advertise the auth key's EXACT tag set —
# a subset is "invalid or not permitted". With one forge key carrying tag:forge,
# tag:forge-3090 and tag:forge-5090, every node arrives wearing all three, and
# max_batch_by_tag / speed_rank can no longer tell a 3090 from a 5090. The Salad
# control plane knows which group (class) each machine is in, so discovery asks it
# (cached, never on the request path) and rewrites the class tags to the one that
# is true. Config, under render_discovery.tailscale:
#
#     salad_groups:
#       org: repolex-ai
#       project: m3rc-magic
#       api_key_file: ~/.config/arke/salad-api-key
#       refresh_seconds: 60
#       tags:                      # Salad group name → the class tag it means
#         forge-3090: "tag:forge-3090"
#         forge-5090: "tag:forge-5090"
#
# A node whose machine id is in no listed group keeps its advertised tags untouched.
# A failed Salad call keeps the last map; no map yet means tags stay as advertised
# (first-match ambiguity, logged once).
_groups_map: dict[str, str] = {}      # machine_id → class tag
_groups_at: float = 0.0
_groups_warned = False


def _salad_groups_spec() -> dict | None:
    s = spec() or {}
    g = s.get("salad_groups")
    return dict(g) if isinstance(g, dict) and g.get("tags") else None


def _salad_api_key(g: dict) -> str | None:
    import os
    path = g.get("api_key_file")
    if not path:
        return None
    try:
        return open(os.path.expanduser(str(path))).read().strip() or None
    except OSError:
        return None


def _fetch_group_map(g: dict) -> dict[str, str]:
    """{machine_id: class tag} for every listed group, from Salad's instances API."""
    key = _salad_api_key(g)
    if not key:
        raise RuntimeError(f"no Salad API key at {g.get('api_key_file')}")
    base = (f"https://api.salad.com/api/public/organizations/{g['org']}"
            f"/projects/{g['project']}/containers")
    out: dict[str, str] = {}
    for group, tag in (g.get("tags") or {}).items():
        req = urllib.request.Request(f"{base}/{group}/instances",
                                     headers={"Salad-Api-Key": key, "User-Agent": "arke-discovery"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            doc = json.loads(resp.read().decode())
        for inst in doc.get("instances") or []:
            mid = str(inst.get("machine_id") or "")
            if mid:
                out[mid] = str(tag)
    return out


def group_map() -> dict[str, str]:
    """The cached machine→class map, refreshed at most every refresh_seconds."""
    global _groups_map, _groups_at
    g = _salad_groups_spec()
    if g is None:
        return {}
    every = float(g.get("refresh_seconds", 60) or 60)
    if _time.time() - _groups_at < every and _groups_map:
        return _groups_map
    try:
        fresh = _fetch_group_map(g)
        _groups_map, _groups_at = fresh, _time.time()
    except Exception as ex:                                   # noqa: BLE001
        print(f"arke-discovery salad_groups FAILED {type(ex).__name__}: {str(ex)[:120]} "
              f"(keeping {len(_groups_map)} machine(s))", file=sys.stderr)
        _groups_at = _time.time()                             # back off, do not hammer
    return _groups_map


def apply_group_tags(found: dict[str, dict], machine_tag: dict[str, str],
                     class_tags: set[str]) -> dict[str, dict]:
    """Pure: for each peer named forge-<machine_id> with a known group, replace its
    class tags (the members of `class_tags`) with the one true class tag, keeping
    every other tag in order. Unknown machines are left exactly as advertised."""
    for name, peer in found.items():
        mid = name.split("-", 1)[1] if "-" in name else name
        true_tag = machine_tag.get(mid)
        if not true_tag:
            continue
        kept = [t for t in peer.get("tags") or [] if t not in class_tags]
        peer["tags"] = kept + [true_tag]
    return found
