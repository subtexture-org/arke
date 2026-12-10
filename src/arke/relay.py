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
render server." POST /servers/active changes it (kept in the state directory); nothing else in the
system ever names a forge host.

THE POOL (v0.2, 2026-08-26): with a second render box live, backend selection —
and therefore the ONE-GPU-JOB-PER-BOX guard — moved HERE from Iris (Iris keeps an
admission semaphore sized to the pool; the per-box serialization lives where the
box is chosen, which is this module). `render_pool.enabled` in arke.yml names the
backends GPU POSTs may dispatch across; absent/empty → [active] (v0.1 behavior,
single box, unchanged). Each backend has its own one-job lock: a GPU POST takes
the first FREE backend in pool order; all busy → the route layer's 503 (which
Iris relays into the bounce-no-burn requeue contract). Reads and every other
passthrough still go to `active` only — dispatch applies to GPU work alone.
"""
from __future__ import annotations

import json

import datetime as _dt
import http.client as _http_client
import os
import sys
import threading
import time as _time
import urllib.error
import urllib.request

from . import config, paths, telemetry

_TRANSIENT = (urllib.error.URLError, TimeoutError,
              _http_client.RemoteDisconnected, _http_client.IncompleteRead,
              ConnectionError)


class UpstreamUnavailable(Exception):
    """No response from the active render server at all (refused/unreachable/hung-up).
    The route layer turns this into Arke's own 503. Anything the forge ANSWERS —
    including its own 503s — is relayed verbatim instead."""


def servers() -> dict[str, str]:
    """Every render server Arke can address: the static `render_servers` from
    arke.yml plus whatever arke.discovery has found READY on the tailnet. A static
    name wins a clash — the file is the operator's word, the tailnet is the fleet's."""
    from . import discovery  # local: discovery imports config only, never relay
    return {**discovery.servers(), **(config.get("render_servers", default={}) or {})}


# The active server chosen at run time. It is kept in the state directory, never in
# the user's config file: `active` in config is the initial value, and
# POST /servers/active writes active.json beside it in state.
_active: str | None = None
_active_loaded = False


def _config_active() -> str:
    return str(config.get("active", default="") or "")


def _stored_active() -> str | None:
    """The choice in active.json, or None when there is none or it no longer applies.
    The file records which config `active` it replaced; once the user edits `active`
    in config, the config is the newer word and the stored choice is ignored."""
    path = paths.active_file()
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        print(f"arke: WARNING, ignoring unreadable {path} ({type(e).__name__}: {e})",
              file=sys.stderr)
        return None
    if not isinstance(doc, dict) or not doc.get("active"):
        return None
    if doc.get("configActive") != _config_active():
        return None
    return str(doc["active"])


def active_name() -> str:
    """The active render server's name; "" when none is configured or chosen."""
    global _active, _active_loaded
    if not _active_loaded:
        _active, _active_loaded = _stored_active(), True
    return _active or _config_active()


def unconfigured(*, needs_active: bool) -> str | None:
    """Why no render can be attempted at all, or None when one can. `needs_active` is
    true for every request except a pool-dispatched GPU job. Distinct from "busy" and
    "backend_down": nothing is wrong with a server, there is none to ask."""
    from . import discovery
    where = config.config_file()
    if not (config.get("render_servers") or discovery.spec()):
        return f"no render server is configured: add one under render_servers in {where}"
    if needs_active and not active_name():
        return (f"no active render server: set `active` in {where} "
                f"or POST /servers/active")
    if not needs_active and not pool_names() and not discovery.spec():
        return (f"no render server is in the pool: set `active` or "
                f"render_pool.enabled in {where}")
    return None


def server_url(name: str) -> str:
    """Resolve a NAMED render server to its URL — the one resolution point."""
    url = servers().get(name)
    if not url:
        raise UpstreamUnavailable(
            f"render server {name!r} is not in render_servers")
    return url.rstrip("/")


def active_url() -> str:
    """The render server Arke is CURRENTLY pointed at (reads + non-GPU passthrough)."""
    return server_url(active_name())


def server_headers(name: str) -> dict[str, str]:
    """Extra request headers for a NAMED server, never sent to any other:
      render_server_headers.<name>        literal header values
      render_server_header_files.<name>   header name -> secret file holding its value
      render_server_auth_files.<name>     secret file holding user:password (HTTP Basic)
    A DISCOVERED node with none of these carries the discovery credential instead."""
    from . import credentials, discovery
    own = credentials.headers(
        f"render_server_headers.{name}",
        config.get("render_server_headers", name, default={}),
        config.get("render_server_header_files", name, default={}),
        files_key=f"render_server_header_files.{name}")
    auth_file = config.get("render_server_auth_files", name, default=None)
    if auth_file:
        cred = credentials.read_secret(auth_file)
        if cred is None:
            credentials._warn_once(f"no credential at {credentials.resolve(auth_file)} "
                                   f"(named by render_server_auth_files.{name})")
        own.update(credentials.basic_auth(cred))
    if own or not discovery.is_discovered(name):
        return own
    return discovery.headers()


# ── the render pool: per-backend one-job locks (the guard that moved from Iris) ──
#
# One lock per named backend, created on first touch. A GPU POST holds its backend's
# lock for the whole relay — so a box NEVER sees two concurrent GPU jobs through the
# perimeter (the clxbox-OOM invariant, now per-box instead of global). The locks are
# in-process state: Arke is the single door, so single-process is single-authority.
_backend_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(name: str) -> threading.Lock:
    with _locks_guard:
        return _backend_locks.setdefault(name, threading.Lock())


def pool_names() -> list[str]:
    """The backends GPU POSTs dispatch across, in dispatch-preference order.
    `render_pool.enabled` in config, filtered to known servers; absent/empty →
    [active] — exactly v0.1's single-box behavior."""
    from . import discovery
    pool = config.get("render_pool", "enabled", default=None) or []
    known = servers()
    names = [n for n in pool if n in known]
    if discovery.pool_enabled():
        # Discovered nodes join AFTER the static pool: the operator's boxes keep
        # first refusal, the fleet takes the overflow. Each is one honest name.
        names += [n for n in discovery.servers() if n not in names]
    return names or ([active_name()] if active_name() else [])


def pool_busy() -> dict[str, bool]:
    """Which pool backends are currently holding a GPU job (for /health & /servers)."""
    return {n: _lock_for(n).locked() for n in pool_names()}


def pool_ceiling() -> dict:
    """How many GPU jobs the pool can hold (one per backend) and how many it is
    holding: the numbers a busy refusal carries, so one bounce tells a caller the
    pool's size."""
    return {"max_in_flight": len(pool_names()),
            "current_in_flight": sum(1 for v in pool_busy().values() if v)}


def server_max_batch(name: str):
    """Per-server capacity limit: `render_server_limits.<name>.max_batch` — the most
    images ONE request may ask of this backend. None = unlimited. Exists for
    gateway-fronted backends whose ingress hard-caps request duration (Salad's
    gateway maxes at 100s; a 65s/image node can never answer a batch in time)."""
    v = config.get("render_server_limits", name, "max_batch", default=None)
    if v is not None:
        return int(v)
    from . import discovery
    return discovery.max_batch_for(name) if discovery.is_discovered(name) else None


_ORDERS = ("best_fit", "fastest", "pool")
_order_warned = False


def _dispatch_order() -> list[str]:
    """The pool in the order a job should TRY it, per `render_pool.order`. Default
    `best_fit`: tightest fit first — backends sorted by their max_batch cap ascending,
    uncapped last, pool order preserved within a cap. So a batch-1 job lands on a
    3090 while the 5090s stay free for the batch-6 behind it, and a big card takes
    small work only when nothing smaller is free (2026-09-03). `pool` is plain pool
    order; `fastest` is described below. An unknown value is warned about once and
    treated as `best_fit`."""
    names = pool_names()
    inf = float("inf")

    def cap(n):
        c = server_max_batch(n)
        return c if c is not None else inf

    mode = config.get("render_pool", "order", default="best_fit")
    if mode not in _ORDERS:
        global _order_warned
        if not _order_warned:
            _order_warned = True
            print(f"arke: WARNING, unknown render_pool.order {mode!r}; using 'best_fit' "
                  f"(known: {', '.join(_ORDERS)})", file=sys.stderr)
        mode = "best_fit"
    if mode == "pool":
        return names
    if mode == "fastest":
        # FASTEST FIRST (2026-09-04). Once every flight is the same size — Horae
        # sends batch 4 — best-fit never reaches the cap-6 cards: a
        # cap-4 card is almost always free when a job lands, so the fastest, most
        # expensive cards only ever answer health polls. `render_pool.speed_rank`
        # is the operator's word on who is fastest (lower first), matched by
        # backend name or by tailnet tag; unranked backends go last, and within a
        # rank the tighter cap wins so a big card still yields to an equal-speed
        # small one. Best-fit stays available as `order: best_fit`.
        from . import discovery
        rank = config.get("render_pool", "speed_rank", default={}) or {}

        def speed(n):
            if n in rank and rank[n] is not None:
                return float(rank[n])
            tagged = [float(rank[t]) for t in discovery.tags_of(n)
                      if t in rank and rank[t] is not None]
            return min(tagged) if tagged else inf
        return sorted(names, key=lambda n: (speed(n), cap(n)))
    return sorted(names, key=cap)


def pool_by_cap() -> dict:
    """Free/busy counts per max_batch class — the reading Horae would need if it
    ever sizes flights to what is free: {"1": {"free": 3, "busy": 1}, "3": {...},
    "unlimited": {...}}. A reading, not a promise: a slot can be taken between
    this answer and the next request, and the 503 bounce still covers that."""
    out: dict[str, dict] = {}
    for n in pool_names():
        cap = server_max_batch(n)
        key = str(cap) if cap is not None else "unlimited"
        slot = out.setdefault(key, {"free": 0, "busy": 0, "backends": []})
        slot["busy" if _lock_for(n).locked() else "free"] += 1
        slot["backends"].append(n)
    return out


# Dispatch decisions are serialized. The check "does this door have a machine
# spare?" and the lock acquisition that consumes that machine MUST be one
# indivisible step — otherwise two threads both read "1 free" and both claim it,
# which is precisely the two-jobs-on-one-node bug this guard exists to prevent.
# Cheap to hold: every acquire below is non-blocking, so this is a few microseconds
# of bookkeeping, never the render itself.
_dispatch_guard = threading.Lock()


def acquire_render_backend(*, only: str | None = None,
                           images: int | None = None) -> str | None:
    """Claim a backend for ONE GPU job: first free backend in pool order (or the single
    named one, for jobs pinned to a specific box — e.g. upscale needs the active box's
    upscaler models). `images` is the job's image count (batch_size × n_iter) when the
    caller knows it; a backend with a max_batch limit is SKIPPED when the job exceeds
    it — or when the count is unknown (never hand an unsized job to a capped box).
    Returns the claimed name, or None if everything's busy/ineligible — the route
    layer turns None into the 503 the bounce contract expects. MUST be paired with
    release_render_backend() in a finally."""
    with _dispatch_guard:
        for n in ([only] if only else _dispatch_order()):
            if n not in servers():
                continue
            limit = server_max_batch(n)
            if limit is not None and (images is None or images > limit):
                continue
            if _lock_for(n).acquire(blocking=False):
                return n
    return None


def fits_anywhere(images: int | None) -> bool:
    """Is there ANY pool backend — busy or not — that could take this job as-is?
    Unknown image count counts as fitting (the caller cannot size what it cannot
    read). False means the job's shape, not the fleet's load, is the problem."""
    if images is None:
        return True
    for n in pool_names():
        cap = server_max_batch(n)
        if cap is None or images <= cap:
            return True
    return False


def shape_for(images: int, cap: int) -> tuple[int, int]:
    """The (batch_size, n_iter) that renders exactly `images` on a card capped at
    `cap` per pass: the FEWEST passes whose batch divides the count evenly.
    6 on a cap-3 card → (3, 2); 6 on cap 4 → (3, 2); 5 on cap 3 → (1, 5) — a prime
    count can only go one at a time, and one at a time always fits."""
    for n_iter in range(1, images + 1):
        if images % n_iter == 0 and images // n_iter <= cap:
            return images // n_iter, n_iter
    return 1, images


def acquire_reshaped(images: int) -> tuple[str, int, int] | None:
    """When no backend can take `images` in one pass, claim the FREE backend with
    the LARGEST cap and say how to stage the job on it: (name, batch_size, n_iter).
    Forge renders n_iter passes of batch_size on that one card and returns ONE
    response with every image and its own receipt — Arke changes only how the
    work is staged, never what is rendered, and merges nothing.

    WHY (2026-09-03): Horae claims lowest-id first and requeues a 503 with
    no attempt burned. Six batch-6 rows at the head of the queue with no 5090
    online would have every worker cycling claim→503→requeue on the same six rows
    forever — a head-of-line block that stops the whole soul. Rendering them
    slowly on a smaller card is strictly better than rendering nothing.
    Reached whenever no card that fits the job in one pass is FREE (2026-09-03;
    before that only when none existed). Biggest free cap wins, so a 4-image job
    with clxbox busy lands as 2×2 on an idle 5090-class node rather than idling
    five nodes to wait for the one card with cap 4. Slow beats still."""
    with _dispatch_guard:
        candidates = [(server_max_batch(n) or 0, i, n) for i, n in enumerate(pool_names())
                      if n in servers() and server_max_batch(n) is not None]
        for cap, _, n in sorted(candidates, key=lambda c: (-c[0], c[1])):
            if _lock_for(n).acquire(blocking=False):
                bs, it = shape_for(images, cap)
                return n, bs, it
    return None


def job_shape(body: bytes | None) -> dict | None:
    """The size of a txt2img/img2img job, read from its JSON body:
    {images, batch_size, n_iter, steps, width, height}, where images is
    batch_size × n_iter. None when the body is not a JSON object or a field is not a
    number; such a job is unsized, and an unsized job never lands on a capped server.
    The one body parser: dispatch and the request log both use it."""
    try:
        d = json.loads(body or b"{}")
        if not isinstance(d, dict):
            return None
        batch_size = int(d.get("batch_size", 1) or 1)
        n_iter = int(d.get("n_iter", 1) or 1)
        return {"images": batch_size * n_iter, "batch_size": batch_size, "n_iter": n_iter,
                "steps": int(d.get("steps", 0) or 0),
                "width": int(d.get("width", 0) or 0), "height": int(d.get("height", 0) or 0)}
    except (ValueError, TypeError, AttributeError):
        return None


def release_render_backend(name: str) -> None:
    _lock_for(name).release()


def switch(name: str) -> bool:
    """Point Arke at a different named render server and record the choice in the
    state directory so it survives a restart. Raises KeyError if the name isn't a
    server Arke knows. Returns whether the choice was written; if the state file
    cannot be written the switch still takes effect for this process."""
    global _active, _active_loaded
    if name not in servers():
        raise KeyError(name)
    _active, _active_loaded = name, True
    path = paths.active_file()
    doc = {"active": name, "configActive": _config_active(),
           "setAt": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")}
    written = True
    try:
        # Atomic: a crash leaves either the old file or the new one, never half of one.
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(doc) + "\n")
        os.replace(tmp, path)
    except OSError as e:
        written = False
        print(f"arke: WARNING, could not record the active server in {path} "
              f"({type(e).__name__}: {e}); it holds until restart", file=sys.stderr)
    print(f"arke-switch: active render server → {name!r} ({active_url()})",
          file=sys.stderr)
    return written


def relay(upstream_path: str, *, method: str = "GET", body: bytes | None = None,
          content_type: str | None = None, query: str = "",
          timeout: float | None = None, server: str | None = None) -> tuple[int, bytes, str]:
    """Forward ONE request to {server-or-active}/{upstream_path} and return
    (status, body_bytes, content_type) verbatim. `server` names a specific backend
    (the dispatch path — the caller holds that backend's lock); None → active.

    `timeout` is the socket timeout for THIS call. GETs (info reads) pass a small
    one; POSTs pass None — a render POST blocks in the forge's global queue_lock
    until the job completes (waiting in the FIFO is queued, not stuck), and the
    whole point of the perimeter is that nobody times a render out.

    THE ONE LOG SITE: every upstream request logs one `arke-req` line with method,
    path, outcome, elapsed, and the resolved upstream URL — one grep shows all
    forge traffic through the perimeter.
    """
    name = server or active_name()
    base = server_url(name)
    url = base + "/" + upstream_path.strip("/") + (f"?{query}" if query else "")

    # Images and pixels per request ride on the log line so cost per image per
    # machine class can be computed from this log alone (joined with the Salad
    # instance samples in ~/.config/arke/fleet-samples.csv).
    shape = ""
    if method == "POST" and body and upstream_path.strip("/").endswith(("txt2img", "img2img")):
        j = job_shape(body)
        if j is not None:
            shape = (f" images={j['images']} batch={j['batch_size']} steps={j['steps']}"
                     f" px={j['width']}x{j['height']}")

    def _log(outcome: str, elapsed: float):
        ts = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")
        print(f"arke-req {ts} {method} {upstream_path.strip('/')} [{name}] {outcome} "
              f"{elapsed:.2f}s{shape} {url}", file=sys.stderr)

    def _done(status: int | None, error: Exception | None) -> None:
        """Log the call and record it for /arke/health."""
        elapsed = _time.monotonic() - t0
        _log(f"HTTP{status}" if status is not None else f"FAIL:{type(error).__name__}", elapsed)
        telemetry.record_forward("forge", method, status, elapsed * 1000)
        if status is not None:
            telemetry.note(f"forge/{name}", status=status)
        else:
            telemetry.note(f"forge/{name}", error=f"{type(error).__name__}: {error}")

    headers = {"Content-Type": content_type} if content_type else {}
    headers.update(server_headers(name))
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    t0 = _time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            _done(resp.status, None)
            return resp.status, payload, resp.headers.get("Content-Type", "application/json")
    except urllib.error.HTTPError as e:
        # The forge answered with an error status → relay its EXACT code + body.
        ctype = e.headers.get("Content-Type", "application/json") if e.headers else "application/json"
        _done(e.code, None)
        return e.code, e.read(), ctype
    except _TRANSIENT as e:
        _done(None, e)
        raise UpstreamUnavailable(
            f"render server {name!r} unreachable at {base}: "
            f"{type(e).__name__}: {e}") from e
