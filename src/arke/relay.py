"""arke.relay — THE ONE socket in Arke.

Every byte Arke sends to a render server goes through relay() below — the single
urllib call in the codebase (the same one-chokepoint law as Iris's neoforge_proxy:
if you need to reach a forge and this doesn't fit, EXTEND this module — do not open
a socket elsewhere).

TRUE PROXY: relay the upstream status code + body VERBATIM whenever the forge
answers (200 / 4xx / 5xx alike — never remapped, never interpreted). Arke
originates a status ONLY when there is no upstream response at all
(unreachable / refused / crashed) → UpstreamUnavailable → the route layer's 503.

SWITCHING lives here too: active_url() is the ONE resolution point for "which
render server." POST /servers/active changes it (persisted); nothing else in the
system ever names a forge host.
"""
from __future__ import annotations

import datetime as _dt
import http.client as _http_client
import sys
import time as _time
import urllib.error
import urllib.request

from . import config

_TRANSIENT = (urllib.error.URLError, TimeoutError,
              _http_client.RemoteDisconnected, _http_client.IncompleteRead,
              ConnectionError)


class UpstreamUnavailable(Exception):
    """No response from the active render server at all (refused/unreachable/hung-up).
    The route layer turns this into Arke's own 503. Anything the forge ANSWERS —
    including its own 503s — is relayed verbatim instead."""


def servers() -> dict[str, str]:
    return dict(config.get("render_servers", default={}) or {})


def active_name() -> str:
    return str(config.get("active", default="clxbox"))


def active_url() -> str:
    """The render server Arke is CURRENTLY pointed at — the one resolution point."""
    url = servers().get(active_name())
    if not url:
        raise UpstreamUnavailable(
            f"active render server {active_name()!r} is not in render_servers")
    return url.rstrip("/")


def switch(name: str) -> str:
    """Point Arke at a different named render server, persisted across restarts.
    Raises KeyError if the name isn't configured — you can only switch to a server
    Arke knows about."""
    if name not in servers():
        raise KeyError(name)
    config.persist("active", name)
    print(f"arke-switch: active render server → {name!r} ({active_url()})",
          file=sys.stderr)
    return name


def relay(upstream_path: str, *, method: str = "GET", body: bytes | None = None,
          content_type: str | None = None, query: str = "",
          timeout: float | None = None) -> tuple[int, bytes, str]:
    """Forward ONE request to {active}/{upstream_path} and return
    (status, body_bytes, content_type) verbatim.

    `timeout` is the socket timeout for THIS call. GETs (info reads) pass a small
    one; POSTs pass None — a render POST blocks in the forge's global queue_lock
    until the job completes (waiting in the FIFO is queued, not stuck), and the
    whole point of the perimeter is that nobody times a render out.

    THE ONE LOG SITE: every upstream request logs one `arke-req` line with method,
    path, outcome, elapsed, and the resolved upstream URL — one grep shows all
    forge traffic through the perimeter.
    """
    base = active_url()
    url = base + "/" + upstream_path.strip("/") + (f"?{query}" if query else "")

    def _log(outcome: str, elapsed: float):
        ts = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")
        print(f"arke-req {ts} {method} {upstream_path.strip('/')} {outcome} "
              f"{elapsed:.2f}s {url}", file=sys.stderr)

    headers = {"Content-Type": content_type} if content_type else {}
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    t0 = _time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            _log(f"HTTP{resp.status}", _time.monotonic() - t0)
            return resp.status, payload, resp.headers.get("Content-Type", "application/json")
    except urllib.error.HTTPError as e:
        # The forge answered with an error status → relay its EXACT code + body.
        ctype = e.headers.get("Content-Type", "application/json") if e.headers else "application/json"
        _log(f"HTTP{e.code}", _time.monotonic() - t0)
        return e.code, e.read(), ctype
    except _TRANSIENT as e:
        _log(f"FAIL:{type(e).__name__}", _time.monotonic() - t0)
        raise UpstreamUnavailable(
            f"render server {active_name()!r} unreachable at {base}: "
            f"{type(e).__name__}: {e}") from e
