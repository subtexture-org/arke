"""arke.gen — generation servers that queue their own work, behind one address.

A KIND is one model reached through one upstream API (kind `ltx` = LTX video through
ComfyUI's HTTP API). Each kind has one or more SERVERS that speak that API. Arke
keeps a table of which servers answer and how long their queues are, picks one when
asked to, and otherwise forwards requests byte for byte. It never reads, wraps or
changes a request or a response: the caller speaks the upstream API itself, so a
different server of the same API slots in with no change on the caller's side.

    GET  /gen                              every kind and its servers
    GET  /gen/{kind}                       one kind
    ANY  /gen/{kind}/pick/{upstream path}  Arke picks a server, forwards, and names
                                           its choice in the response header
                                           X-Arke-Server
    ANY  /gen/{kind}/on/{server}/{path}    forwards to that server

A caller starts a job with `pick` (the first upload, or the submit), reads
X-Arke-Server, and sends everything else about that job with `on/<that server>`.

A kind with `forward: false` is a listing only: `GET /gen/{kind}` reports its servers,
and `pick` and `on` answer 404. Still pictures are such a kind. Their renders go
through `/forge-neo`, where the render pool holds one job per server; a second path to
the same servers would get around that.

Statuses Arke itself originates (each body carries "origin": "arke"):
    404  unknown kind or server, or a kind that is a listing only
    503  reason "backend_down": no server of the kind answers (pick), or the named
         server did not answer (on). The body lists the kind's servers.
Everything else is the upstream's own status and body.

Adding a model is a config block, not code:

    gen:
      probe_seconds: 15
      forward_timeout_s: 300           # optional: the longest one forwarded call may take.
                                       # Raise it for a far server that receives uploads slowly.
      kinds:
        ltx:
          api: comfyui                 # told to callers; Arke does not act on it
          probe_path: /queue           # GET; any 200 means the server is up
          queue_fields:                # optional: where the probe's JSON holds the
            running: queue_running     # queue (a list or a number); used to pick
            pending: queue_pending     # the least busy server
          servers:
            clxbox:
              url: http://100.76.220.61:8188
              info: {max_seconds: 15}  # relayed to callers as written
            salad:
              tailscale: {hostname_prefix: "ltx-", port: 8000}   # or tag: "tag:ltx"
              auth_file: ~/.config/arke/comfy-api-auth           # user:password
              info: {max_seconds: 12, paid: true}

A `tailscale` server stands for every ONLINE tailnet machine whose hostname starts
with the prefix (or carries the tag); each appears in the table under its own
hostname, so a provider swapping machines needs no edit here.

The probe is a background thread. Nothing restarts a server and nothing is hidden:
a server that stops answering shows `up: false` with the error.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from . import config

_PROBE_TIMEOUT_S = 6.0
_FORWARD_TIMEOUT_S = 300.0     # default; gen.forward_timeout_s overrides it. The slowest call is
                               # a transfer to a far clip server (a start image up, a clip down).
_guard = threading.Lock()
_table: dict[str, dict[str, dict]] = {}     # kind → server name → row
_thread: threading.Thread | None = None

# Response headers relayed to the caller. Everything about the body's meaning; nothing
# about the hop (length and encoding are restated by Arke's own response).
RELAY_HEADERS = ("content-type", "content-disposition", "cache-control", "last-modified", "etag")


def spec() -> dict:
    s = config.get("gen", default=None)
    return s if isinstance(s, dict) else {}


def kinds() -> dict[str, dict]:
    k = spec().get("kinds")
    return k if isinstance(k, dict) else {}


def forwards(kind: str) -> bool:
    """False for a kind that is a listing only (`forward: false`)."""
    return (kinds().get(kind) or {}).get("forward", True) is not False


def _auth_header(server: dict) -> dict[str, str]:
    path = server.get("auth_file")
    if not path:
        return {}
    cred = open(os.path.expanduser(str(path))).read().strip()
    return {"Authorization": "Basic " + base64.b64encode(cred.encode()).decode()}


def _tailscale_peers(ts: dict, status: dict) -> dict[str, str]:
    """Online tailnet machines matching `hostname_prefix` or `tag` → {hostname: url}.
    Pure, so it can be tested on a canned `tailscale status --json` document."""
    prefix, tag, port = ts.get("hostname_prefix"), ts.get("tag"), ts["port"]
    found: dict[str, str] = {}
    for peer in (status.get("Peer") or {}).values():
        if not peer.get("Online"):
            continue
        host = str(peer.get("HostName") or "")
        if prefix and not host.startswith(str(prefix)):
            continue
        if tag and tag not in (peer.get("Tags") or []):
            continue
        ips = [ip for ip in (peer.get("TailscaleIPs") or []) if ":" not in ip]
        if host and ips:
            found[host] = f"http://{ips[0]}:{port}"
    return found


def _tailscale_status() -> dict:
    binary = str(spec().get("tailscale_bin") or "tailscale")
    out = subprocess.run([binary, "status", "--json"], capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip()[:200])
    return json.loads(out.stdout)


def _expand(kind: dict, status: dict | None) -> dict[str, dict]:
    """The kind's configured servers → {name: {url, auth, info}}, with each
    `tailscale` entry replaced by the machines it matches right now."""
    out: dict[str, dict] = {}
    for name, s in (kind.get("servers") or {}).items():
        s = s or {}
        base = {"auth": _auth_header(s), "info": s.get("info") or {}}
        if s.get("url"):
            out[str(name)] = base | {"url": str(s["url"]).rstrip("/")}
        elif isinstance(s.get("tailscale"), dict) and status is not None:
            for host, url in _tailscale_peers(s["tailscale"], status).items():
                out[host] = base | {"url": url, "from": str(name)}
    return out


def _count(doc, field) -> int | None:
    v = doc.get(field) if isinstance(doc, dict) and field else None
    if isinstance(v, list):
        return len(v)
    return v if isinstance(v, int) else None


def _probe(kind: dict, server: dict) -> dict:
    row = {"url": server["url"], "up": False, "running": None, "pending": None,
           "error": None, "info": server["info"], "checked": time.time()}
    if server.get("from"):
        row["from"] = server["from"]
    try:
        req = urllib.request.Request(server["url"] + str(kind["probe_path"]), headers=server["auth"])
        with urllib.request.urlopen(req, timeout=_PROBE_TIMEOUT_S) as r:
            body = r.read()
        row["up"] = True
        fields = kind.get("queue_fields") or {}
        if fields:
            doc = json.loads(body)
            row["running"] = _count(doc, fields.get("running"))
            row["pending"] = _count(doc, fields.get("pending"))
    except Exception as e:                            # noqa: BLE001
        row["error"] = f"{type(e).__name__}: {e}"[:160]
    return row


def refresh() -> None:
    """Probe every server of every kind once and replace the table."""
    ks = kinds()
    needs_ts = any(isinstance((s or {}).get("tailscale"), dict)
                   for k in ks.values() for s in (k.get("servers") or {}).values())
    status = None
    if needs_ts:
        try:
            status = _tailscale_status()
        except Exception as e:                        # noqa: BLE001
            print(f"arke-gen tailscale status FAILED {type(e).__name__}: {str(e)[:120]}",
                  file=sys.stderr)
    new: dict[str, dict[str, dict]] = {}
    for kname, kind in ks.items():
        servers = _expand(kind, status)
        rows = {n: _probe(kind, s) for n, s in servers.items()}
        for n, s in servers.items():
            rows[n]["_auth"] = s["auth"]
        new[str(kname)] = rows
    with _guard:
        was = {(k, n): r["up"] for k, rows in _table.items() for n, r in rows.items()}
        _table.clear()
        _table.update(new)
    for k, rows in new.items():
        for n, r in rows.items():
            if was.get((k, n)) != r["up"]:
                print(f"arke-gen {k}/{n} {'UP' if r['up'] else 'DOWN'} {r['url']}"
                      + (f" ({r['error']})" if r["error"] else ""), file=sys.stderr)


def _public(row: dict) -> dict:
    out = {k: v for k, v in row.items() if not k.startswith("_") and k != "checked"}
    out["checked_age_s"] = round(time.time() - row["checked"], 1)
    return out


def snapshot(kind: str | None = None) -> dict:
    """The table as callers see it. `available` is true when at least one server of
    the kind answered its last probe."""
    with _guard:
        table = {k: dict(rows) for k, rows in _table.items()}
    out = {}
    for kname, k in kinds().items():
        rows = table.get(kname, {})
        out[kname] = {"api": k.get("api"),
                      "forward": k.get("forward", True) is not False,
                      "available": any(r["up"] for r in rows.values()),
                      "servers": {n: _public(r) for n, r in rows.items()}}
    if kind is not None:
        return out[kind]
    return {"kinds": out}


def pick(kind: str) -> str | None:
    """The up server with the shortest queue; the earlier one in the table on a tie."""
    with _guard:
        rows = list((_table.get(kind) or {}).items())
    up = [(n, r) for n, r in rows if r["up"]]
    if not up:
        return None
    return min(up, key=lambda nr: (nr[1]["running"] or 0) + (nr[1]["pending"] or 0))[0]


def server(kind: str, name: str) -> dict | None:
    with _guard:
        row = (_table.get(kind) or {}).get(name)
        return dict(row) if row else None


class Unreachable(Exception):
    """The server gave no HTTP response at all."""


def forward(kind: str, name: str, row: dict, path: str, *, method: str, body: bytes | None,
            content_type: str | None, query: str) -> tuple[int, bytes, dict[str, str]]:
    """One request to one server, as it came. Returns the upstream's status, body and
    the relayed headers. An HTTP error status is an answer, not a failure."""
    url = f"{row['url']}/{path}" + (f"?{query}" if query else "")
    headers = dict(row.get("_auth") or {})
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body if body else None, method=method, headers=headers)
    t0 = time.time()
    try:
        try:
            with urllib.request.urlopen(req, timeout=float(spec().get("forward_timeout_s") or _FORWARD_TIMEOUT_S)) as r:
                status, payload, hdrs = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            status, payload, hdrs = e.code, e.read(), e.headers
    except Exception as e:                            # noqa: BLE001
        print(f"arke-gen {kind}/{name} {method} {path} FAIL:{type(e).__name__} "
              f"{time.time() - t0:.2f}s {url}", file=sys.stderr)
        with _guard:
            live = (_table.get(kind) or {}).get(name)
            if live is not None:
                live["up"], live["error"] = False, f"{type(e).__name__}: {e}"[:160]
        raise Unreachable(f"{type(e).__name__}: {e}") from e
    print(f"arke-gen {kind}/{name} {method} {path} HTTP{status} {time.time() - t0:.2f}s "
          f"{len(payload)}B", file=sys.stderr)
    out = {h: hdrs[h] for h in RELAY_HEADERS if hdrs.get(h)}
    return status, payload, out


def _loop() -> None:
    while True:
        try:
            refresh()
        except Exception as e:                        # noqa: BLE001
            print(f"arke-gen probe FAILED {type(e).__name__}: {str(e)[:160]}", file=sys.stderr)
        time.sleep(float(spec().get("probe_seconds") or 15))


def start() -> None:
    global _thread
    if not kinds():
        return
    with _guard:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_loop, name="arke-gen", daemon=True)
        _thread.start()
    print(f"arke-gen: kinds {sorted(kinds())}", file=sys.stderr)
