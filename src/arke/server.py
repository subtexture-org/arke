"""arke.server: the HTTP surface.

Arke is a gateway in front of image and video render servers. Callers talk to one
address; Arke picks the server, allows each GPU one job at a time, and relays the
answer unchanged.

ROUTES
    /forge-neo/{path}             passthrough to a Forge-compatible server:
                                  `/forge-neo/sdapi/v1/txt2img` reaches the server's
                                  `/sdapi/v1/txt2img`. Method, query string, body,
                                  status and response body are relayed as they are.
    GET  /gen                     the generation kinds and which servers answer
    GET  /gen/{kind}              one kind's servers
    ANY  /gen/{kind}/pick/{path}  forward to the least busy server of a kind
    ANY  /gen/{kind}/on/{server}/{path}   forward to one named server
    GET  /servers                 the render servers and which one is active
    POST /servers/active          switch the active server ({"name": "<server>"})
    GET  /arke/health, /health    Arke's own state, from memory (no upstream call)
    GET  /arke/whoami             who Arke takes the caller to be

DISPATCH. txt2img and img2img POSTs go to a free server in `render_pool`, each
server under its own one-job lock. When every server is busy Arke answers its own
503 with reason "busy". Upscale (extra-single-image) is a GPU job too, but stays on
the active server. Everything else goes to the active server with no lock. With no
pool configured the pool is the active server alone.

WHAT ARKE DOES NOT DO: no queue and no recipes. The body of a render request is
read only to count its images when a server in the pool has a `max_batch` limit,
and changed only to restage a job as several passes (batch_size and n_iter).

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

from . import __version__, config, controls, relay, telemetry
from . import subtexture_auth as auth


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Start the background threads (all daemon threads; each idles when its config
    block is absent): tailnet discovery, the fleet sampler, the generation-server
    probe, the rented-group reader, the render-server health poller. None of them is on the render path."""
    from . import discovery, fleet_sampler, gen, groups
    telemetry.started_at = time.time()
    discovery.start()
    fleet_sampler.start()
    gen.start()
    groups.start()
    telemetry.start()
    yield


# ── who may call what ─────────────────────────────────────────────────────────────
# The rules are Subtexture's and live in subtexture_auth; this block only sorts
# Arke's routes into its three classes.
#   open   GET /arke/health, /health, /arke/whoami, /openapi.json
#   admin  /servers/active: the machine owner (owner.json) when enforced; when
#          permissive no token is needed, but a token that is sent must be the owner's
#   read   GET /arke/controls: as use, but a service's grant may hold arke:read,
#          arke:use or arke:admin. A page that only shows state needs no more.
#   change POST /arke/controls/{id}: the machine owner, as for admin, or a service
#          the machine owner granted the scope arke:admin. That scope is never in
#          the default grants; the owner adds it on purpose.
#   use    everything else. Enforced: a valid token; a service's token needs the
#          scope arke:use in its grant. Permissive: no token needed, a bad one is 401.
SCOPE = "arke:use"
ADMIN_SCOPE = "arke:admin"
READ_SCOPES = ("arke:read", SCOPE, ADMIN_SCOPE)
_OPEN = {"/arke/health", "/health", "/arke/whoami", "/openapi.json"}
gate = auth.Gate()


def route_class(method: str, path: str) -> str:
    if method == "GET" and path in _OPEN:
        return "open"
    if path == "/servers/active":
        return "admin"
    if method == "POST" and path.startswith("/arke/controls/"):
        return "change"
    if method == "GET" and path == "/arke/controls":
        return "read"
    return "use"


def _authorize(request: Request) -> None:
    kind = route_class(request.method, request.url.path)
    if kind == "change":
        _check_change(request.headers.get("authorization"))
    elif kind == "read":
        _check_read(request.headers.get("authorization"))
    elif kind != "open":
        gate.check(kind, request.headers.get("authorization"), SCOPE)


def _check_read(authorization: str | None) -> None:
    """Allow a read of the controls list or raise Denial: the use rule, except that
    a service's grant needs only one of READ_SCOPES."""
    caller = gate.check("use", authorization)
    if caller is not None and not any(caller.allows_scope(s) for s in READ_SCOPES):
        auth.require_scope(caller, READ_SCOPES[0])


def _check_change(authorization: str | None) -> None:
    """Allow a change to a control or raise Denial. A service may when the machine
    owner granted it arke:admin; a grant from anyone else does not count. Anyone
    else is held to the admin rule: the machine owner's own token, or no token at
    all on a permissive machine."""
    caller = gate.identify(authorization)
    if caller is None or caller.actor is None:
        gate.check("admin", authorization)
        return
    auth.require_scope(caller, ADMIN_SCOPE)
    try:
        owner = gate.keys().owner()
    except auth.AuthError as e:
        raise auth.Denial.forbidden(f"the machine owner cannot be read: {e}") from e
    if owner is None or not owner.matches(caller):
        raise auth.Denial.forbidden(
            f"{ADMIN_SCOPE} counts only in a grant from the machine owner; this grant "
            f"is from {caller.subject}")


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
    extra = {h: request.headers[h] for h in gen.pass_headers(kind) if h in request.headers}
    try:
        status, payload, headers = await run_in_threadpool(
            gen.forward, kind, name, row, path, method=request.method, body=body,
            content_type=request.headers.get("content-type"), query=request.url.query,
            extra_headers=extra)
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
        "configuredCapabilities": sorted(({"forge"} if render_configured else set()) | set(gen.kinds())),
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


@app.get("/arke/controls")
def list_controls(request: Request) -> dict:
    """Everything a person can switch in Arke; see arke.controls for an entry."""
    try:
        _check_change(request.headers.get("authorization"))
        can, reason = True, None
    except auth.Denial as denial:
        can, reason = False, denial.reason
    return {"service": "arke", "controls": controls.entries(can, reason)}


@app.post("/arke/controls/{control_id}")
async def change_control(control_id: str, request: Request) -> Response:
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        body = None
    try:
        entry = controls.change(control_id, body)
    except controls.Refused as refused:
        return Response(json.dumps(refused.body()), status_code=refused.status,
                        media_type="application/json")
    return Response(json.dumps(entry), status_code=202 if entry["state"] == "changing" else 200,
                    media_type="application/json")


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


# The GPU paths, the only ones dispatch looks at. txt2img and img2img may land on any
# free pool server; extra-single-image (upscale) stays on the active server, whose
# upscaler models are known to be present. When a pool server has a
# `render_server_limits.<name>.max_batch` limit (for a server behind a gateway that
# cuts long requests off), the job's image count is read from the body so a server
# that cannot take the job is skipped. Without such a limit no body is read.
_GPU_DISPATCH_PATHS = {"sdapi/v1/txt2img", "sdapi/v1/img2img"}
_GPU_PINNED_PATHS = {"sdapi/v1/extra-single-image"}


def _job_images(body: bytes) -> int | None:
    """batch_size × n_iter from a GPU POST body — how many images the job asks for.
    None on unparseable body (an unsized job never lands on a capped server)."""
    shape = relay.job_shape(body)
    return shape["images"] if shape else None


def _reshape_body(body: bytes, batch_size: int, n_iter: int) -> bytes:
    """Restage a render as batch_size × n_iter. Only those two values change. The
    body is parsed and written out again, so spacing and escapes may differ."""
    obj = json.loads(body)
    obj["batch_size"] = batch_size
    obj["n_iter"] = n_iter
    return json.dumps(obj).encode()


@app.api_route("/forge-neo/{path:path}",
               methods=["GET", "POST", "PUT", "DELETE"])
async def forge_neo(path: str, request: Request) -> Response:
    """The passthrough. Everything after `/forge-neo/` is the upstream path; method,
    query string, body, and the response's status and body are relayed unchanged.
    GPU POSTs dispatch across the render pool; everything else goes to the active
    server. The relay runs in the thread pool so a long render never blocks the
    event loop.

    GETs get a short socket timeout. POST, PUT and DELETE get none: a render
    waiting its turn on the server is queued, not stuck."""
    body = await request.body()
    timeout = config.get("timeouts", "read_s", default=15) if request.method == "GET" else None

    # Claim a server for GPU work. When all are busy Arke answers its own 503, which
    # a caller can retry without counting it as a failed job.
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
            # No server that takes this many images in one pass is free: either
            # none exists, or one exists but is busy while smaller ones sit idle.
            # With reshaping on (the default) both cases are staged as several
            # passes on the largest free limited server (see acquire_reshaped).
            # With it off, the answer is "oversize" only when no server could ever
            # take the job, so a caller can tell the job's shape from fleet load.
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
        # The reason is "busy", never "down": every server in the pool is healthy
        # and working, and a caller must be able to tell that from an outage.
        # `fleet` carries the pool's size and how much of it is in use, so one
        # refusal tells a caller the ceiling it hit.
        # `scope` says what the refusal is about: "request" means retrying the
        # same job will not help (split it or set it aside); "fleet" means try
        # again shortly, nothing is wrong with the job. "oversize" is the only
        # request-scoped reason.
        if oversize:
            # The job fits no pool server as it is and reshaping is off: a distinct
            # reason, so a caller can split the job instead of retrying it.
            return Response(json.dumps({"error": "job exceeds every backend's max_batch",
                                        "origin": "arke", "reason": "oversize", "scope": "request",
                                        "capacity_by_class": relay.pool_by_cap()}),
                            status_code=503, media_type="application/json")
        # A free server skipped only because it is resting after a failed connection
        # is an outage, not load: say "backend_down", as the failed call itself did.
        resting = [n for n in relay.pool_names()
                   if relay.resting(n) and not relay.pool_busy().get(n)]
        if resting:
            return Response(json.dumps({"error": f"render server(s) unreachable: {', '.join(resting)}",
                                        "origin": "arke", "reason": "backend_down",
                                        "scope": "fleet", "resting": resting}),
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
        # No upstream response at all. This one is "down": the chosen server did
        # not answer.
        return Response(json.dumps({"error": str(e), "origin": "arke",
                                    "reason": "backend_down", "scope": "fleet"}),
                        status_code=503, media_type="application/json")
    finally:
        if backend is not None:
            relay.release_render_backend(backend)
    return Response(payload, status_code=status, media_type=ctype)
