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
import sys
import threading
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
    """Every render server Arke can address: the static `render_servers` from
    arke.yml plus whatever arke.discovery has found READY on the tailnet. A static
    name wins a clash — the file is the operator's word, the tailnet is the fleet's."""
    from . import discovery  # local: discovery imports config only, never relay
    return {**discovery.servers(), **(config.get("render_servers", default={}) or {})}


def active_name() -> str:
    return str(config.get("active", default="clxbox"))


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
    """Extra request headers for a NAMED server (`render_server_headers.<name>` in
    config) — how a gateway-fronted backend gets its auth (e.g. Salad-Api-Key).
    Empty for servers that need none; never sent to any other server. A DISCOVERED
    node carries the discovery credential instead (forge --api-auth, as Basic)."""
    from . import discovery
    own = dict(config.get("render_server_headers", name, default={}) or {})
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
    return names or [active_name()]


def pool_busy() -> dict[str, bool]:
    """Which pool backends are currently holding a GPU job (for /health & /servers)."""
    return {n: _lock_for(n).locked() for n in pool_names()}


def pool_ceiling() -> dict:
    """How many GPU jobs the pool can ACTUALLY hold right now, and how many it is
    holding — the numbers a refusal should carry so one bounce teaches a caller our
    real size instead of just "not now".

    Deliberately the same field names Iris puts in an `admission` refusal
    (max_in_flight / current_in_flight), so a caller reads ONE pair of names whether
    the ceiling it hit was Iris's admission limit or the fleet's real machine count.

    max_in_flight is per DOOR, not per name: a door with a live probe contributes
    the smaller of its name count and its ready-machine count, so a Salad group with
    two names and one surviving replica correctly reports 1. A door with no probe
    (or a stale one) contributes its name count — unchanged from before probes
    existed."""
    seen: set[str] = set()
    ceiling = 0
    for n in pool_names():
        url = servers().get(n, "").rstrip("/") or n
        if url in seen:
            continue
        seen.add(url)
        members = door_members(n)
        ready = door_capacity(n)
        ceiling += len(members) if ready is None else min(len(members), ready)
    return {"max_in_flight": ceiling,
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


def door_members(name: str) -> list[str]:
    """Every pool backend sharing this one's upstream url — its SHARED DOOR.

    Usually just [name]: one name, one box, and the name is an honest claim about
    capacity. It is a longer list only for a gateway-fronted provider, where several
    names deliberately point at one address (salad-1..salad-5 in arke.yml) because
    that is the only way to keep several jobs in the air behind a single url."""
    url = servers().get(name, "").rstrip("/")
    if not url:
        return [name]
    return [n for n in pool_names() if servers().get(n, "").rstrip("/") == url]


def door_capacity(name: str) -> int | None:
    """Machines actually ready behind this backend's shared door, or None when we
    have no probe / no fresh reading. None means UNKNOWN and the caller must fall
    back to the name count — it never means zero."""
    from . import capacity  # local import: capacity imports relay, not the reverse

    url = servers().get(name, "").rstrip("/")
    return capacity.capacity_for_url(url) if url else None


def _dispatch_order() -> list[str]:
    """The pool in the order a job should TRY it. Default `render_pool.best_fit`
    (on): tightest fit first — backends sorted by their max_batch cap ascending,
    uncapped last, pool order preserved within a cap. So a batch-1 job lands on a
    3090 while the 5090s stay free for the batch-6 behind it, and a big card takes
    small work only when nothing smaller is free (2026-09-03). Off → plain pool
    order, exactly as before."""
    names = pool_names()
    inf = float("inf")

    def cap(n):
        c = server_max_batch(n)
        return c if c is not None else inf

    mode = config.get("render_pool", "order", default=None)
    if mode is None:                       # the older boolean, kept honest
        mode = "best_fit" if config.get("render_pool", "best_fit", default=True) else "pool"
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
    release_render_backend() in a finally.

    LIVE-CAPACITY GUARD (2026-08-30). A free lock used to be sufficient proof that a
    box was available. It is not, once several names share one url: when a Salad
    replica dies its names stay free, so this function would hand out two concurrent
    jobs, the gateway would put both on the one surviving node, and both would die on
    the ~125s wall at roughly double their normal time. That is what 24 of 29
    same-second paired gateway kills were on the night of 2026-08-30. So a name is
    now skipped when its shared door already has as many jobs in flight as the
    provider says it has ready machines. UNKNOWN capacity changes nothing — see
    arke.capacity for why unknown must never collapse into zero."""
    with _dispatch_guard:
        for n in ([only] if only else _dispatch_order()):
            if n not in servers():
                continue
            limit = server_max_batch(n)
            if limit is not None and (images is None or images > limit):
                continue
            ready = door_capacity(n)
            if ready is not None:
                in_flight = sum(1 for m in door_members(n) if _lock_for(m).locked())
                if in_flight >= ready:
                    continue          # door is at its real machine count, not its name count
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
            # SAME capacity gate as acquire_render_backend (2026-09-03, found live):
            # without it this path handed out all five s3-* names while Salad had
            # three machines — the gateway stacked two jobs on one box and both
            # died at its 125 s wall. Seven 524s in six minutes. A name is not a card.
            ready = door_capacity(n)
            if ready is not None:
                in_flight = sum(1 for m in door_members(n) if _lock_for(m).locked())
                if in_flight >= ready:
                    continue
            if _lock_for(n).acquire(blocking=False):
                bs, it = shape_for(images, cap)
                return n, bs, it
    return None


def release_render_backend(name: str) -> None:
    _lock_for(name).release()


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
        try:
            j = json.loads(body)
            n = int(j.get("batch_size", 1) or 1) * int(j.get("n_iter", 1) or 1)
            shape = (f" images={n} batch={int(j.get('batch_size', 1) or 1)} steps={int(j.get('steps', 0) or 0)}"
                     f" px={int(j.get('width', 0) or 0)}x{int(j.get('height', 0) or 0)}")
        except (ValueError, TypeError, AttributeError):
            shape = ""

    def _log(outcome: str, elapsed: float):
        ts = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")
        print(f"arke-req {ts} {method} {upstream_path.strip('/')} [{name}] {outcome} "
              f"{elapsed:.2f}s{shape} {url}", file=sys.stderr)

    headers = {"Content-Type": content_type} if content_type else {}
    headers.update(server_headers(name))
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
            f"render server {name!r} unreachable at {base}: "
            f"{type(e).__name__}: {e}") from e
