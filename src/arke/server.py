"""arke.server — the second bow.

Arke is the OUTER PERIMETER for the rendering servers: a standalone passthrough on
:1216 that fronts the forge-neo sdapi surface VERBATIM under the `forge-neo/` prefix
and lets the stack switch between render servers (clxbox / crunch / chora) at exactly
one point. Iris is Arke's only caller (bind is 127.0.0.1); Arke is the only thing
that talks to the forges. Internal subtexture callers go through Iris; Iris goes
through Arke; Arke goes through the wire.

THE SURFACE (deliberately small, v0.1):
    /forge-neo/{path}       — the passthrough. `/forge-neo/sdapi/v1/txt2img` hits the
                              active forge's `/sdapi/v1/txt2img`. Other than the prefix,
                              the sdapi is matched EXACTLY: method, query string, body,
                              status code, and response body all relay verbatim. Any
                              future rendering tool fronts here the same way.
    GET  /servers           — the named render servers + which one is active.
    POST /servers/active    — switch the active server ({"name": "crunch"}), persisted.
    GET  /health            — Arke's own liveness (does NOT probe the forge — read
                              /forge-neo/internal/ping for that, deliberately).

THE POOL (v0.2, 2026-08-26): the ONE-GPU-JOB-PER-BOX guard moved here from Iris,
because it belongs where backend selection happens. GPU POSTs (txt2img/img2img)
dispatch to the first FREE backend in `render_pool.enabled`, each backend under its
own one-job lock; all busy → Arke's own 503 (Iris relays it into the bounce-no-burn
requeue). Upscale (extra-single-image) is a GPU job too but stays PINNED to the
active box (upscaler model availability). No pool configured → [active], exactly
the v0.1 single-box behavior.

WHAT ARKE STILL IS NOT: no queueing, no recipe engine, no payload inspection — the
dispatch decision reads only the PATH, never the body. The /options family-defaults
fill stays in Iris (the sole caller).

Starting and stopping: see arke.cli (`arke daemon run|start|stop|restart|status`).
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time

from fastapi import Depends, FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool

from . import __version__, config, relay, telemetry
from . import subtexture_auth as auth


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Start the background threads (all daemon threads; each idles when its config
    block is absent): tailnet discovery, the fleet sampler, the generation-server
    probe, the render-server health poller. None of them is on the render path."""
    from . import discovery, fleet_sampler, gen
    telemetry.started_at = time.time()
    discovery.start()
    fleet_sampler.start()
    gen.start()
    telemetry.start()
    yield


# ── who may call what ─────────────────────────────────────────────────────────────
# The rules are Subtexture's and live in subtexture_auth; this block only sorts
# Arke's routes into its three classes.
#   open   GET /arke/health, /health, /arke/whoami, /openapi.json
#   admin  /servers/active: the machine owner (owner.json) when enforced; when
#          permissive no token is needed, but a token that is sent must be the owner's
#   use    everything else. Enforced: a valid token; a service's token needs the
#          scope arke:use in its grant. Permissive: no token needed, a bad one is 401.
SCOPE = "arke:use"
_OPEN = {"/arke/health", "/health", "/arke/whoami", "/openapi.json"}
gate = auth.Gate()


def route_class(method: str, path: str) -> str:
    if method == "GET" and path in _OPEN:
        return "open"
    if path == "/servers/active":
        return "admin"
    return "use"


def _authorize(request: Request) -> None:
    kind = route_class(request.method, request.url.path)
    if kind != "open":
        gate.check(kind, request.headers.get("authorization"), SCOPE)


app = FastAPI(title="arke", docs_url=None, redoc_url=None, lifespan=_lifespan,
              dependencies=[Depends(_authorize)])


@app.exception_handler(auth.Denial)
def _denied(_request: Request, denial: auth.Denial) -> Response:
    body = {"error": denial.reason, "origin": "arke",
            "reason": "unauthorized" if denial.status == 401 else "forbidden"}
    if denial.required_scope:
        body["scope_required"] = denial.required_scope
    headers = {"WWW-Authenticate": denial.www_authenticate} if denial.www_authenticate else {}
    return Response(json.dumps(body), status_code=denial.status, headers=headers,
                    media_type="application/json")


@app.get("/arke/whoami")
def whoami(request: Request) -> dict:
    """Who Arke takes the caller to be. No Authorization header: caller and actor
    are null. A token that is not accepted: 401, in either mode."""
    caller = gate.identify(request.headers.get("authorization"))
    return auth.whoami_body(caller, service="arke", authMode=gate.mode())


def _gen_refusal(status: int, error: str, **extra) -> Response:
    return Response(json.dumps({"error": error, "origin": "arke"} | extra),
                    status_code=status, media_type="application/json")


@app.get("/gen")
def gen_kinds() -> dict:
    from . import gen
    return gen.snapshot()


@app.get("/gen/{kind}")
def gen_kind(kind: str) -> Response:
    from . import gen
    if kind not in gen.kinds():
        return _gen_refusal(404, f"unknown kind {kind!r}", kinds=sorted(gen.kinds()))
    return Response(json.dumps(gen.snapshot(kind)), media_type="application/json")


async def _gen_forward(kind: str, name: str | None, path: str, request: Request) -> Response:
    """Forward one request to a generation server, unread and unchanged. `name` None
    means Arke picks. See arke.gen for the contract."""
    from . import gen
    if kind not in gen.kinds():
        return _gen_refusal(404, f"unknown kind {kind!r}", kinds=sorted(gen.kinds()))
    if not gen.forwards(kind):
        return _gen_refusal(404, f"kind {kind!r} is a listing only: Arke forwards none of "
                                 f"its requests under /gen", kind=kind,
                            send_to=gen.kinds()[kind].get("send_to"))
    if name is None:
        name = gen.pick(kind)
        if name is None:
            return _gen_refusal(503, f"no {kind} server is answering", reason="backend_down",
                                scope="fleet", kind=kind, servers=gen.snapshot(kind)["servers"])
    row = gen.server(kind, name)
    if row is None:
        return _gen_refusal(404, f"unknown {kind} server {name!r}", kind=kind,
                            servers=gen.snapshot(kind)["servers"])
    body = await request.body()
    try:
        status, payload, headers = await run_in_threadpool(
            gen.forward, kind, name, row, path, method=request.method, body=body,
            content_type=request.headers.get("content-type"), query=request.url.query)
    except gen.Unreachable as e:
        return _gen_refusal(503, f"{kind} server {name!r} did not answer: {e}",
                            reason="backend_down", scope="fleet", kind=kind, server=name,
                            servers=gen.snapshot(kind)["servers"])
    return Response(payload, status_code=status, headers=headers | {"X-Arke-Server": name})


_GEN_METHODS = ["GET", "POST", "PUT", "DELETE"]


@app.api_route("/gen/{kind}/pick/{path:path}", methods=_GEN_METHODS)
async def gen_pick(kind: str, path: str, request: Request) -> Response:
    return await _gen_forward(kind, None, path, request)


@app.api_route("/gen/{kind}/on/{server}/{path:path}", methods=_GEN_METHODS)
async def gen_on(kind: str, server: str, path: str, request: Request) -> Response:
    return await _gen_forward(kind, server, path, request)


def _discovered() -> dict:
    from . import discovery
    return discovery.snapshot()


def auth_mode() -> str:
    """The machine's auth mode, re-read from config at most every two seconds. A
    setting that cannot be read counts as enforced."""
    return gate.mode()


def _render_servers() -> tuple[list[dict], dict]:
    """(per-server last outcome, the upstreamLastAnswer entries) for every render
    server Arke knows: the static ones and every discovered machine."""
    from . import discovery
    known = dict(config.get("render_servers", default={}) or {})
    for name, peer in discovery.snapshot()["peers"].items():
        known.setdefault(name, peer["url"])
    rows, cached = [], {}
    for name, url in known.items():
        key = f"forge/{name}"
        rows.append({"name": name, "url": url} | telemetry.outcome(key))
        cached[key] = telemetry.cached_status(key)
    return rows, cached


def _gen_summary() -> tuple[dict, dict]:
    """(per-kind summary, the upstreamLastAnswer entries) from the gen probe table."""
    from . import gen
    kinds, cached = {}, {}
    for kind, k in gen.snapshot()["kinds"].items():
        kinds[kind] = {"available": k["available"], "forward": k["forward"],
                       "servers": len(k["servers"]),
                       "up": sum(1 for s in k["servers"].values() if s["up"])}
        for name in k["servers"]:
            cached[f"{kind}/{name}"] = telemetry.cached_status(f"{kind}/{name}")
    return kinds, cached


@app.get("/arke/health")
@app.get("/health")
def health() -> dict:
    """Arke's own state, from memory only: no request is made to any other machine
    to answer this (a health check that probes upstream turns monitoring into
    traffic). What it says about upstream servers was learned by the background
    threads and by the calls Arke forwarded; see arke.telemetry.

    `ok` says this process is serving. Whether any render server answers is
    `anyReachable`."""
    from . import gen
    render_rows, render_cached = _render_servers()
    gen_kinds, gen_cached = _gen_summary()
    source = config.source()
    render_configured = bool(render_rows) or _discovery_configured()
    mode = auth_mode()
    return ({"authModeError": gate.mode_error} if gate.mode_error else {}) | {
        "ok": True,
        "service": "arke",
        "version": __version__,
        "port": config.port(),
        "pid": os.getpid(),
        "startedAt": telemetry.iso(telemetry.started_at),
        "uptimeSeconds": round(time.time() - telemetry.started_at, 1),
        "authMode": mode,
        "configFile": str(source) if source else None,
        "configuredCapabilities": (["forge"] if render_configured else []) + sorted(gen.kinds()),
        "active": relay.active_name(),
        "active_url": relay.servers().get(relay.active_name()),
        "servers": sorted(relay.servers()),
        "pool": relay.pool_names(),
        "busy": relay.pool_busy(),
        "discovered": _discovered(),
        "renderServers": render_rows,
        "anyReachable": any(r["reachable"] for r in render_rows),
        "gen": gen_kinds,
        "upstreamLastAnswer": render_cached | gen_cached,
        "lastUpstreamAnswerAt": telemetry.last_good_answer(),
        "last2h": telemetry.last2h.snapshot(),
    }


def _discovery_configured() -> bool:
    from . import discovery
    return discovery.spec() is not None


@app.get("/servers")
def list_servers() -> dict:
    return {"active": relay.active_name(), "servers": relay.servers(),
            "pool": relay.pool_names(), "busy": relay.pool_busy(),
            "discovered": _discovered()}


@app.post("/servers/active")
async def set_active(request: Request) -> Response:
    body = await request.body()
    try:
        doc = json.loads(body or b"{}")
        name = doc.get("name") if isinstance(doc, dict) else None
    except ValueError:
        name = None
    if not name:
        return Response(json.dumps({"error": 'expected {"name": "<server>"}'}),
                        status_code=422, media_type="application/json")
    try:
        persisted = relay.switch(name)
    except KeyError:
        return Response(
            json.dumps({"error": f"unknown server {name!r}",
                        "servers": sorted(relay.servers())}),
            status_code=404, media_type="application/json")
    return Response(json.dumps({"active": name, "url": relay.servers()[name],
                                "persisted": persisted}),
                    media_type="application/json")


# GPU-bound sdapi paths — the ONLY paths the dispatch logic looks at. Dispatch is
# decided by PATH, with ONE amendment to the original payload-blind rule (2026-08-29):
# when the pool contains a server with a `render_server_limits.<name>.max_batch` cap
# (a gateway-fronted backend whose ingress hard-caps request duration — Salad's
# gateway maxes at 100s), the job's image count (batch_size × n_iter) is read from
# the body so capped servers are skipped for jobs that cannot fit. The body is never
# modified, and uncapped pools never have their payloads read at all.
# txt2img/img2img may land on ANY eligible free pool backend; extra-single-image
# (upscale) is pinned to the active box, whose upscaler models are known-present.
_GPU_DISPATCH_PATHS = {"sdapi/v1/txt2img", "sdapi/v1/img2img"}
_GPU_PINNED_PATHS = {"sdapi/v1/extra-single-image"}


def _job_images(body: bytes) -> int | None:
    """batch_size × n_iter from a GPU POST body — how many images the job asks for.
    None on unparseable body (an unsized job never lands on a capped server)."""
    shape = relay.job_shape(body)
    return shape["images"] if shape else None


def _reshape_body(body: bytes, batch_size: int, n_iter: int) -> bytes:
    """Restage a render as batch_size × n_iter. ONLY those two keys change; every
    other byte of the caller's payload is passed through as it arrived."""
    obj = json.loads(body)
    obj["batch_size"] = batch_size
    obj["n_iter"] = n_iter
    return json.dumps(obj).encode()


@app.api_route("/forge-neo/{path:path}",
               methods=["GET", "POST", "PUT", "DELETE"])
async def forge_neo(path: str, request: Request) -> Response:
    """THE passthrough. Everything after `/forge-neo/` is the upstream path, relayed
    verbatim — method, query string, body, and the response's status + body untouched.
    GPU POSTs dispatch across the render pool (first free backend, per-box one-job
    lock); everything else goes to the active server. The relay runs in the threadpool
    so a render POST blocking in the forge's queue_lock never freezes Arke's event
    loop (Arke is pure HTTP — threads are safe here; no MLX within a mile of this repo).

    Timeout policy: GETs (info reads) get a short socket timeout; POST/PUT/DELETE get
    NONE — a render waiting its turn in the forge's FIFO is queued, not stuck."""
    body = await request.body()
    timeout = config.get("timeouts", "read_s", default=15) if request.method == "GET" else None

    # Claim a backend for GPU work. All busy → Arke's own 503 (the SECOND of only two
    # statuses Arke originates) — Iris turns any upstream 5xx into the bounce-no-burn
    # requeue, so "every box busy" costs the ticket nothing.
    p = path.strip("/")
    pooled = request.method == "POST" and p in _GPU_DISPATCH_PATHS
    why = relay.unconfigured(needs_active=not pooled)
    if why:
        return Response(json.dumps({"error": why, "origin": "arke", "reason": "unconfigured",
                                    "scope": "fleet", "config": str(config.config_file())}),
                        status_code=503, media_type="application/json")
    backend: str | None = None
    oversize = False
    if request.method == "POST" and p in _GPU_DISPATCH_PATHS:
        pool_has_caps = any(relay.server_max_batch(n) is not None
                            for n in relay.pool_names())
        images = _job_images(body) if pool_has_caps else None
        backend = relay.acquire_render_backend(images=images)
        if backend is None and images is not None:
            # No card that takes this many images in ONE pass is free. Two cases:
            #   * none EXISTS (fits_anywhere false) — the shape is the problem;
            #   * one exists but is busy while smaller-capped cards sit idle.
            # Both get the same answer when reshaping is on (default): stage it on
            # the biggest FREE capped card as several passes (see acquire_reshaped).
            # The second case was a hole until 2026-09-03 — @nomia's count: 72% of
            # the last 2000 renders are batch 4, so with clxbox (cap 4) busy and five
            # cap-3 Salad nodes idle, Arke answered "busy" and the fleet sat still.
            # A 4-image job as 2×2 on an idle card beats a perfect 4×1 on none.
            # Reshaping off → "oversize" only when nothing could EVER take it, so a
            # caller can tell shape from load and does not retry it as "busy".
            if config.get("render_pool", "reshape", default=True):
                found = relay.acquire_reshaped(images)
                if found is not None:
                    backend, bs, it = found
                    body = _reshape_body(body, bs, it)
                    print(f"arke-reshape {images} images → batch_size={bs} n_iter={it} "
                          f"on {backend} (cap {relay.server_max_batch(backend)})",
                          file=sys.stderr)
            elif not relay.fits_anywhere(images):
                oversize = True
    elif request.method == "POST" and p in _GPU_PINNED_PATHS:
        backend = relay.acquire_render_backend(only=relay.active_name())
    else:
        # non-GPU passthrough: no lock, active server (relay resolves it)
        backend = None
    if request.method == "POST" and p in (_GPU_DISPATCH_PATHS | _GPU_PINNED_PATHS) \
            and backend is None:
        # reason=BUSY, never "down" (@nomia, 2026-08-29): every box in the pool is
        # healthy and working. A saturated fleet reporting "down" several times a
        # minute is how the word stops meaning anything — and the day something IS
        # down it would look identical to a busy Tuesday. Iris relays this value
        # verbatim into its own 503 so callers can assert on it.
        #
        # `fleet` carries the CEILING (2026-08-30). Iris's admission refusal has
        # always said how big it is; Arke's said only "not now", so a caller that
        # kept hitting the fleet ceiling rather than the admission ceiling learned
        # nothing from being refused — ~90 uninformative bounces an hour. Same field
        # names as Iris's admission block on purpose: one pair to read, whichever
        # ceiling you hit.
        # `scope` (@nomia, 2026-09-03): is this refusal about THIS ROW ("request" —
        # retrying the same job will not help; split it or park it) or about the
        # FLEET ("fleet" — try again shortly, nothing is wrong with the job)? Horae
        # reads scope before its word list, so a new reason word can never be
        # mis-sorted as long as it carries its scope. oversize is the only
        # request-scoped word today.
        if oversize:
            # The job cannot be staged as-is on ANY pool backend and reshaping is off:
            # a distinct word, so Horae can split the flight instead of retrying.
            return Response(json.dumps({"error": "job exceeds every backend's max_batch",
                                        "origin": "arke", "reason": "oversize", "scope": "request",
                                        "capacity_by_class": relay.pool_by_cap()}),
                            status_code=503, media_type="application/json")
        return Response(json.dumps({"error": "all render backends busy",
                                    "origin": "arke", "reason": "busy", "scope": "fleet",
                                    "busy": relay.pool_busy(),
                                    "fleet": relay.pool_ceiling(),
                                    "capacity_by_class": relay.pool_by_cap()}),
                        status_code=503, media_type="application/json")
    try:
        status, payload, ctype = await run_in_threadpool(
            relay.relay, path,
            method=request.method,
            body=body or None,
            content_type=request.headers.get("content-type"),
            query=request.url.query,
            timeout=timeout,
            server=backend,
        )
    except relay.UpstreamUnavailable as e:
        # No upstream response at all — the other status Arke originates. This one
        # genuinely IS down: the chosen box did not answer.
        return Response(json.dumps({"error": str(e), "origin": "arke",
                                    "reason": "backend_down", "scope": "fleet"}),
                        status_code=503, media_type="application/json")
    finally:
        if backend is not None:
            relay.release_render_backend(backend)
    return Response(payload, status_code=status, media_type=ctype)
