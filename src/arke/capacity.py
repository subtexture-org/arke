"""arke.capacity — how many machines are ACTUALLY behind a shared door.

WHY THIS EXISTS, in one sentence: the pool is a list of NAMES, and a name is a
claim about capacity that nothing verifies.

One name per box is honest — the name IS the box. It stops being honest the moment
several names point at the SAME url, which is what Salad forces on us: every replica
sits behind one Container Gateway address, so the only way to keep N renders in the
air is to give that one address N names (salad-1..salad-5, identical urls, see
arke.yml). Those names are then pure assertion. Nothing behind them is checked.

WHAT THAT COST, measured (2026-08-30, ~03:00Z). A replica died. Both names stayed
in the config and both locks stayed free, so acquire_render_backend handed out two
concurrent jobs, the gateway put both on the ONE surviving node, each took roughly
twice as long, and both were cut off at the gateway's ~125s wall. 24 of 29 gateway
kills that night arrived in same-second PAIRS — the signature of two jobs on one
box, not of two boxes failing. The flights that survived that window ran 114-117s
against a 78s norm, which is the same contention showing up in the successes. Forty
minutes of a fleet sawing away at nothing.

THE FIX: ask the provider how many machines are ready, cache the answer, and never
let a shared door hold more concurrent jobs than it has machines.

NOT THROUGH relay(), AND THAT IS DELIBERATE. relay() is the one socket to a RENDER
SERVER and it stays that. This talks to Salad's CONTROL PLANE (api.salad.com) — a
different service, different auth, and a completely different meaning of failure. A
control-plane outage must never be able to look like a render failure. Same law,
one door per destination; this is a second destination, not a second door.

DEGRADED IS NOT BROKEN. This module can only ever make Arke MORE careful, never
less:
  - probe succeeds        → capacity is that number, and 0 is a real answer
                            (every replica still pulling its image is genuinely 0)
  - probe fails           → keep the last good answer and remember how stale it is
  - malformed response    → UNKNOWN, not 0. A renamed field must not look like an
                            empty fleet.
  - never probed / no config → UNKNOWN, and dispatch falls back to the configured
                            name count, which is exactly the behaviour before this
                            module existed.
Renders never wait on a probe: the refresh runs on its own thread and the dispatch
path only ever reads a cached integer.
"""
from __future__ import annotations

import json
import sys
import threading
import time as _time
import urllib.request

from . import config

# How stale a cached answer may get before we stop trusting it. A probe that has
# been failing for this long is not evidence about the fleet any more, so we drop
# back to UNKNOWN (= today's un-guarded behaviour) rather than dispatching against
# a number from another era. Deliberately several refresh intervals wide: one
# failed probe should not swing dispatch.
_MAX_STALENESS_S = 600.0

_DEFAULT_REFRESH_S = 60.0
_PROBE_TIMEOUT_S = 10.0
_USER_AGENT = "arke-capacity/0.1"


class _Reading:
    """One probe result, kept with the time it was taken. `count is None` means we
    do not know — which is NOT the same as knowing there are zero machines, and the
    two must never collapse into each other."""

    __slots__ = ("count", "at", "error")

    def __init__(self, count: int | None, at: float, error: str | None = None):
        self.count = count
        self.at = at
        self.error = error


_readings: dict[str, _Reading] = {}      # probe name → last reading
_readings_guard = threading.Lock()
_refresher: threading.Thread | None = None
_refresher_guard = threading.Lock()


def probes() -> dict[str, dict]:
    """`render_capacity_probes.<name>` from config. Each entry says which shared
    door it governs and how to ask the provider about it:

        render_capacity_probes:
          salad-forge-1:
            kind: salad
            url: https://tahini-cabbage-....salad.cloud   # the door this governs
            org: repolex-ai
            project: m3rc-magic
            container_group: salad-forge-1
            refresh_seconds: 60

    Absent → no probes, capacity is UNKNOWN everywhere, dispatch is unchanged."""
    return dict(config.get("render_capacity_probes", default={}) or {})


def _probe_for_url(url: str) -> tuple[str, dict] | None:
    """The probe governing a given shared door, or None if that door has none."""
    want = (url or "").rstrip("/")
    for name, spec in probes().items():
        if str(spec.get("url", "")).rstrip("/") == want:
            return name, spec
    return None


def _auth_headers(spec: dict) -> dict[str, str]:
    """The provider credential, read from the ONE place it already lives:
    `render_server_headers.<member>` for a server pointing at this door. The key is
    in arke.yml once, behind a YAML anchor; a probe config that carried its own copy
    would be a second copy of a secret, and copies of secrets drift."""
    from . import relay  # local: relay imports nothing from here, keep it that way

    target = str(spec.get("url", "")).rstrip("/")
    for name, url in relay.servers().items():
        if url.rstrip("/") == target:
            headers = relay.server_headers(name)
            if headers:
                return headers
    return {}


def _probe_salad(spec: dict) -> int:
    """Ready-instance count for one Salad container group.

    Raises on anything it cannot read — the caller turns that into UNKNOWN. It must
    raise rather than return 0, because "I could not understand the answer" and
    "the fleet is empty" are opposite facts that would produce the same dispatch.

    `ready` is the field that matters, not `state`: an instance sits at
    state=downloading for the whole 26GB image pull, and during that pull neither
    `state` nor `update_time` ticks. Only `ready` and `pulling_progress` move.
    """
    org = spec["org"]
    project = spec["project"]
    group = spec["container_group"]
    url = (f"https://api.salad.com/api/public/organizations/{org}"
           f"/projects/{project}/containers/{group}/instances")

    req = urllib.request.Request(url, method="GET")
    # SALAD TRAP, cost 10 minutes on 2026-08-30: api.salad.com's edge answers a
    # correctly-authenticated request with 403 Forbidden when the User-Agent is
    # urllib's default "Python-urllib/3.13". ANY other value is accepted. Verified
    # three ways against the live API — default 403, "arke/0.2" 200, "curl/8.7.1"
    # 200, same key, same url, same second. So a 403 here means "we look like a
    # bot", NOT "the key is wrong", and chasing it as an auth problem wastes a
    # morning. The render gateway itself does not care; only the control plane does.
    req.add_header("User-Agent", _USER_AGENT)
    for k, v in _auth_headers(spec).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=_PROBE_TIMEOUT_S) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    instances = payload["instances"]          # KeyError → UNKNOWN, by design
    if not isinstance(instances, list):
        raise TypeError(f"instances is {type(instances).__name__}, expected list")
    return sum(1 for i in instances if i.get("ready") is True)


_KINDS = {"salad": _probe_salad}


def refresh(name: str, spec: dict) -> _Reading:
    """Run one probe and record it. Never raises — a probe that throws becomes a
    recorded failure, because this runs on a background thread whose death would be
    silent and would quietly restore the un-guarded behaviour."""
    kind = str(spec.get("kind", ""))
    probe = _KINDS.get(kind)
    now = _time.time()
    if probe is None:
        reading = _Reading(None, now, f"unknown probe kind {kind!r}")
    else:
        try:
            reading = _Reading(probe(spec), now)
        except Exception as ex:                       # noqa: BLE001 — see docstring
            reading = _Reading(None, now, f"{type(ex).__name__}: {ex}")
    with _readings_guard:
        previous = _readings.get(name)
        # A failed probe does not erase what we last knew. Carry the old count
        # forward with its ORIGINAL timestamp, so staleness keeps counting up from
        # when the number was actually true rather than resetting on every retry.
        if reading.count is None and previous is not None and previous.count is not None:
            reading = _Reading(previous.count, previous.at, reading.error)
        _readings[name] = reading
    if reading.error:
        print(f"arke-capacity {name} PROBE-FAILED {reading.error}"
              f" (using count={reading.count} from {now - reading.at:.0f}s ago)",
              file=sys.stderr)
    return reading


def capacity_for_url(url: str) -> int | None:
    """Machines currently ready behind a shared door. None = UNKNOWN; the caller
    must fall back to its unguarded behaviour rather than treating it as zero."""
    found = _probe_for_url(url)
    if found is None:
        return None
    name = found[0]
    with _readings_guard:
        reading = _readings.get(name)
    if reading is None or reading.count is None:
        return None
    if _time.time() - reading.at > _MAX_STALENESS_S:
        return None
    return reading.count


def snapshot() -> dict[str, dict]:
    """What every probe currently believes, for /health and /servers. Reports
    staleness explicitly so a number on a dashboard can never pass for fresh."""
    now = _time.time()
    with _readings_guard:
        items = list(_readings.items())
    out = {}
    for name, reading in items:
        out[name] = {
            "ready": reading.count,
            "age_s": round(now - reading.at, 1),
            "stale": (now - reading.at) > _MAX_STALENESS_S,
            "error": reading.error,
        }
    return out


def _loop() -> None:
    while True:
        specs = probes()
        if not specs:
            _time.sleep(_DEFAULT_REFRESH_S)
            continue
        interval = _DEFAULT_REFRESH_S
        for name, spec in specs.items():
            refresh(name, spec)
            interval = min(interval,
                           float(spec.get("refresh_seconds", _DEFAULT_REFRESH_S)))
        _time.sleep(max(5.0, interval))


def start() -> None:
    """Begin refreshing in the background. Idempotent; safe when no probes are
    configured (the loop just idles). Daemon, so it never holds up a shutdown."""
    global _refresher
    with _refresher_guard:
        if _refresher is not None and _refresher.is_alive():
            return
        if not probes():
            print("arke-capacity: no render_capacity_probes configured — dispatch"
                  " falls back to the configured name count", file=sys.stderr)
        _refresher = threading.Thread(target=_loop, name="arke-capacity",
                                      daemon=True)
        _refresher.start()
