"""arke.telemetry — what GET /arke/health reports, all of it held in memory.

Nothing here is computed by asking another machine when a health request arrives.
The counters are updated as forwarded calls finish; the per-server outcomes are
updated by those same calls, by the probes the gen and discovery threads already
make, and by one small poller in this module that asks each static render server a
cheap GET every POLL_S seconds.

last2h: 24 buckets of 5 minutes, the same block every Subtexture service reports,
plus p95Ms and maxMs.
  * One event per call Arke FORWARDS to an upstream: a /forge-neo call counts under
    the kind "forge", a /gen/{kind}/... call under its kind.
  * GET requests are not counted: they are info reads and queue polls, not work.
  * failed = the upstream did not answer at all, or answered 5xx. processed = every
    other forwarded call. The two never overlap, and meanMs is over both.
  * A 503 that Arke itself originates (busy, oversize, unconfigured) is not an
    event: nothing was forwarded, so it is neither processed nor failed.

Upstream outcomes: one record per server, keyed "forge/<name>" for a render server
and "<kind>/<name>" for a generation server. Any HTTP status is an answer (the
machine is reachable); no response at all is an error.
"""
from __future__ import annotations

import datetime
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import config

BUCKET_S = 300
BUCKETS = 24
POLL_S = 10.0
PROBE_TIMEOUT_S = 3.0
_SAMPLES_PER_BUCKET = 5000        # durations kept per bucket for the p95; counts are exact

started_at = time.time()


def iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc) \
        .isoformat(timespec="seconds").replace("+00:00", "Z")


class Last2h:
    """A ring of BUCKETS buckets, each BUCKET_S wide. Pure apart from the lock, and
    takes the clock as an argument so it can be tested with a fake one."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (bucket number, {kind: [processed, failed, total ms]}, [ms, ...], max ms)
        self._slots: list[list] = [[-1, {}, [], 0.0] for _ in range(BUCKETS)]

    def record(self, kind: str, ok: bool, ms: float, now: float | None = None) -> None:
        n = int((time.time() if now is None else now) // BUCKET_S)
        i = n % BUCKETS
        with self._lock:
            slot = self._slots[i]
            if slot[0] > n:
                return                                   # older than the window this slot holds
            if slot[0] != n:
                slot = self._slots[i] = [n, {}, [], 0.0]
            c = slot[1].setdefault(kind, [0, 0, 0.0])    # processed, failed, total ms
            c[0 if ok else 1] += 1
            c[2] += ms
            if len(slot[2]) < _SAMPLES_PER_BUCKET:
                slot[2].append(ms)
            slot[3] = max(slot[3], ms)

    def snapshot(self, now: float | None = None) -> dict:
        n = int((time.time() if now is None else now) // BUCKET_S)
        oldest = n - BUCKETS + 1
        totals: dict[str, list] = {}
        per_p = [0] * BUCKETS                             # oldest to newest
        per_f = [0] * BUCKETS
        samples: list[float] = []
        longest = 0.0
        with self._lock:
            for idx, kinds, ms_list, slot_max in self._slots:
                if oldest <= idx <= n:
                    for k, (p, f, ms) in kinds.items():
                        t = totals.setdefault(k, [0, 0, 0.0])
                        t[0] += p
                        t[1] += f
                        t[2] += ms
                        per_p[idx - oldest] += p
                        per_f[idx - oldest] += f
                    samples.extend(ms_list)
                    longest = max(longest, slot_max)
        processed = sum(t[0] for t in totals.values())
        failed = sum(t[1] for t in totals.values())
        calls = processed + failed
        total_ms = sum(t[2] for t in totals.values())
        samples.sort()
        p95 = samples[min(len(samples) - 1, int(0.95 * len(samples)))] if samples else None
        return {
            "processed": processed,
            "failed": failed,
            "meanMs": round(total_ms / calls, 1) if calls else None,
            "p95Ms": round(p95, 1) if p95 is not None else None,
            "maxMs": round(longest, 1) if calls else None,
            "byKind": {k: {"processed": p, "failed": f,
                           "meanMs": round(ms / (p + f), 1) if p + f else None}
                       for k, (p, f, ms) in sorted(totals.items())},
            "bucketSeconds": BUCKET_S,
            "bucketStartEpoch": oldest * BUCKET_S,
            "processedBuckets": per_p,
            "failedBuckets": per_f,
        }


last2h = Last2h()


def record_forward(kind: str, method: str, status: int | None, ms: float) -> None:
    """Count one forwarded call. `status` None means the upstream did not answer."""
    if method.upper() == "GET":
        return
    last2h.record(kind, status is not None and status < 500, ms)


# ── per-server outcomes ──────────────────────────────────────────────────────────
_outcomes: dict[str, dict] = {}
_outcomes_lock = threading.Lock()
_last_good_at: float | None = None


def note(key: str, *, status: int | None = None, error: str | None = None,
         now: float | None = None) -> None:
    """Record what one server last did: an HTTP status (it answered) or an error (it
    did not)."""
    global _last_good_at
    at = time.time() if now is None else now
    with _outcomes_lock:
        rec = _outcomes.setdefault(key, {"lastAnswerAt": None, "lastStatus": None,
                                         "lastErrorAt": None, "lastError": None})
        if status is not None:
            rec["lastAnswerAt"], rec["lastStatus"] = at, int(status)
            if status < 500:
                _last_good_at = at if _last_good_at is None else max(_last_good_at, at)
        else:
            rec["lastErrorAt"], rec["lastError"] = at, str(error or "no answer")[:160]


def outcome(key: str) -> dict:
    """{reachable, lastAnswerAt, lastStatus, lastErrorAt, lastError} for one server.
    `reachable` is None until there is any evidence, then whether the most recent
    evidence was an answer."""
    with _outcomes_lock:
        rec = dict(_outcomes.get(key) or {})
    answered, failed = rec.get("lastAnswerAt"), rec.get("lastErrorAt")
    reachable = None if answered is None and failed is None else (answered or 0) >= (failed or 0)
    return {"reachable": reachable,
            "lastAnswerAt": iso(answered), "lastStatus": rec.get("lastStatus"),
            "lastErrorAt": iso(failed), "lastError": rec.get("lastError")}


def cached_status(key: str) -> dict:
    """One entry of health's upstreamLastAnswer map."""
    o = outcome(key)
    if o["reachable"] is None:
        return {"status": "unknown", "asOf": None}
    if o["reachable"]:
        return {"status": "up", "asOf": o["lastAnswerAt"], "httpStatus": o["lastStatus"]}
    return {"status": "down", "asOf": o["lastErrorAt"], "error": o["lastError"]}


def last_good_answer() -> str | None:
    """When any upstream last answered below 500, or None if none has."""
    with _outcomes_lock:
        return iso(_last_good_at)


def reset() -> None:
    """Forget everything (tests, and a fresh start)."""
    global last2h, _last_good_at, started_at
    last2h = Last2h()
    with _outcomes_lock:
        _outcomes.clear()
        _last_good_at = None
    started_at = time.time()


# ── the poller: one cheap GET to each static render server ──────────────────────
_thread: threading.Thread | None = None
_thread_lock = threading.Lock()


def _probe_spec() -> tuple[float, str]:
    seconds = config.get("health", "probe_seconds", default=POLL_S)
    path = str(config.get("health", "probe_path", default="/internal/ping") or "/")
    return float(seconds if seconds is not None else POLL_S), "/" + path.lstrip("/")


def _probe(name: str, url: str, path: str, headers: dict[str, str]) -> None:
    key = f"forge/{name}"
    was = outcome(key)["reachable"]
    try:
        req = urllib.request.Request(url.rstrip("/") + path, headers=headers)
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_S) as r:
            note(key, status=r.status)
    except urllib.error.HTTPError as e:
        note(key, status=e.code)                      # an error status is still an answer
    except Exception as e:                            # noqa: BLE001 — a probe never raises
        note(key, error=f"{type(e).__name__}: {e}")
    now = outcome(key)
    if now["reachable"] != was:
        print(f"arke-health forge/{name} {'UP' if now['reachable'] else 'DOWN'} {url}"
              + (f" ({now['lastError']})" if not now["reachable"] else ""), file=sys.stderr)


def poll_once(pool: ThreadPoolExecutor) -> None:
    """Probe every static render server once. Discovered machines and generation
    servers are not probed here: their own threads already do, and report in."""
    from . import relay
    _, path = _probe_spec()
    static = dict(config.get("render_servers", default={}) or {})
    list(pool.map(lambda kv: _probe(kv[0], str(kv[1]), path, relay.server_headers(kv[0])),
                  static.items()))


def _poll_loop() -> None:
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="arke-health") as pool:
        while True:
            seconds, _ = _probe_spec()
            try:
                poll_once(pool)
            except Exception as e:                    # noqa: BLE001 — the poller never dies
                print(f"arke-health poll FAILED {type(e).__name__}: {str(e)[:160]}",
                      file=sys.stderr)
            time.sleep(max(1.0, seconds))


def start() -> None:
    """Begin polling. Does nothing when no static render server is configured or
    `health.probe_seconds` is 0."""
    global _thread
    seconds, _ = _probe_spec()
    if seconds <= 0 or not config.get("render_servers", default={}):
        return
    with _thread_lock:
        if _thread is None:
            _thread = threading.Thread(target=_poll_loop, name="arke-health", daemon=True)
            _thread.start()
