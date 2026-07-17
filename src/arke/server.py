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

WHAT ARKE IS NOT (v0.1): no queueing, no GPU guard, no recipe engine, no payload
inspection. The one-GPU-job invariant and the /options family-defaults fill live in
Iris (the sole caller) — Arke stays a dumb, honest pipe so switching stays trivial.

Startup: `arke start` — the single entry point, no other options or switches.
"""
from __future__ import annotations

import json
import sys

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool

from . import config, relay

app = FastAPI(title="arke", docs_url=None, redoc_url=None)


@app.get("/health")
def health() -> dict:
    """Arke's own liveness + current pointing. Local state only — never touches the
    forge (a health check that probes upstream turns monitoring into traffic)."""
    return {
        "ok": True,
        "service": "arke",
        "active": relay.active_name(),
        "active_url": relay.servers().get(relay.active_name()),
        "servers": sorted(relay.servers()),
    }


@app.get("/servers")
def list_servers() -> dict:
    return {"active": relay.active_name(), "servers": relay.servers()}


@app.post("/servers/active")
async def set_active(request: Request) -> Response:
    body = await request.body()
    try:
        name = json.loads(body or b"{}").get("name")
    except ValueError:
        name = None
    if not name:
        return Response(json.dumps({"error": 'expected {"name": "<server>"}'}),
                        status_code=422, media_type="application/json")
    try:
        relay.switch(name)
    except KeyError:
        return Response(
            json.dumps({"error": f"unknown server {name!r}",
                        "servers": sorted(relay.servers())}),
            status_code=404, media_type="application/json")
    return Response(json.dumps({"active": name, "url": relay.servers()[name]}),
                    media_type="application/json")


@app.api_route("/forge-neo/{path:path}",
               methods=["GET", "POST", "PUT", "DELETE"])
async def forge_neo(path: str, request: Request) -> Response:
    """THE passthrough. Everything after `/forge-neo/` is the upstream path, relayed
    verbatim to the active render server — method, query string, body, and the
    response's status + body untouched. The relay runs in the threadpool so a render
    POST blocking in the forge's queue_lock never freezes Arke's event loop (Arke is
    pure HTTP — threads are safe here; there is no MLX within a mile of this repo).

    Timeout policy: GETs (info reads) get a short socket timeout; POST/PUT/DELETE get
    NONE — a render waiting its turn in the forge's FIFO is queued, not stuck."""
    body = await request.body()
    timeout = config.get("timeouts", "read_s", default=15) if request.method == "GET" else None
    try:
        status, payload, ctype = await run_in_threadpool(
            relay.relay, path,
            method=request.method,
            body=body or None,
            content_type=request.headers.get("content-type"),
            query=request.url.query,
            timeout=timeout,
        )
    except relay.UpstreamUnavailable as e:
        # The ONLY status Arke originates: no upstream response at all.
        return Response(json.dumps({"error": str(e), "origin": "arke"}),
                        status_code=503, media_type="application/json")
    return Response(payload, status_code=status, media_type=ctype)


def _serve() -> None:
    import uvicorn
    bind = config.get("server", "bind", default="127.0.0.1")
    port = int(config.get("server", "port", default=1216))
    print(f"arke: fronting {relay.active_name()!r} ({relay.servers().get(relay.active_name())}) "
          f"on {bind}:{port}", file=sys.stderr)
    uvicorn.run(app, host=bind, port=port, log_level="warning")


def main() -> None:
    """Single startup point: `arke start`. No other options or switches (for now —
    a fuller CLI comes later, deliberately)."""
    args = sys.argv[1:]
    if args == ["start"]:
        _serve()
    else:
        print("usage: arke start", file=sys.stderr)
        raise SystemExit(2)
