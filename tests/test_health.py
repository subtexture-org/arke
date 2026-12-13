"""GET /arke/health: the body, the two-hour counters, the per-server outcomes."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient


def _stub(status_for=lambda path: 200):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _handle(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            out = b'{"queue_running": [], "queue_pending": []}'
            self.send_response(status_for(self.path))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        do_GET = do_POST = do_PUT = do_DELETE = _handle

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _dead_url() -> str:
    dead = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    url = f"http://127.0.0.1:{dead.server_address[1]}"
    dead.server_close()
    return url


@pytest.fixture
def rig(monkeypatch):
    from arke import config, gen, relay, server
    up = _stub(lambda path: 500 if "boom" in path else 200)
    url = f"http://127.0.0.1:{up.server_address[1]}"
    monkeypatch.setattr(config, "_cache", {
        "render_servers": {"box-a": url, "gone": _dead_url()}, "active": "box-a",
        "render_pool": {"enabled": ["box-a"]},
        "gen": {"kinds": {"video": {"api": "comfyui", "probe_path": "/queue",
                                    "servers": {"v1": {"url": url}}}}}})
    monkeypatch.setattr(relay, "_backend_locks", {})
    monkeypatch.setattr(gen, "_table", {})
    monkeypatch.setattr(gen, "start", lambda: None)
    with TestClient(server.app) as c:
        yield c, url
    up.shutdown()
    up.server_close()


IRIS_LAST2H = {"processed", "failed", "meanMs", "byKind", "bucketSeconds", "bucketStartEpoch",
               "processedBuckets", "failedBuckets"}


def test_both_paths_give_the_same_body_with_every_field(rig):
    from arke import __version__
    c, url = rig
    a, b = c.get("/arke/health").json(), c.get("/health").json()
    for volatile in ("uptimeSeconds",):
        a.pop(volatile), b.pop(volatile)
    assert a == b
    assert a["ok"] is True and a["service"] == "arke" and a["version"] == __version__
    assert a["authMode"] == "permissive"
    assert isinstance(a["pid"], int) and a["port"] == 1216
    assert a["startedAt"].endswith("Z")
    assert a["configFile"] is None                      # the test config is in memory only
    assert a["configuredCapabilities"] == ["forge", "video"]
    # the fields callers and operators already read
    assert a["active"] == "box-a" and a["active_url"] == url
    assert a["servers"] == ["box-a", "gone"] and a["pool"] == ["box-a"]
    assert a["busy"] == {"box-a": False}
    assert set(a["discovered"]) == {"peers", "age_s", "stale", "error"}
    # nothing has been asked yet
    assert [r["name"] for r in a["renderServers"]] == ["box-a", "gone"]
    assert all(r["reachable"] is None for r in a["renderServers"])
    assert a["anyReachable"] is False
    assert a["upstreamLastAnswer"]["forge/box-a"] == {"status": "unknown", "asOf": None}
    assert a["lastUpstreamAnswerAt"] is None
    two = a["last2h"]
    assert set(two) == IRIS_LAST2H | {"p95Ms", "maxMs"}
    assert two["bucketSeconds"] == 300 and two["bucketStartEpoch"] % 300 == 0
    assert len(two["processedBuckets"]) == 24 and len(two["failedBuckets"]) == 24
    assert (two["processed"], two["failed"], two["meanMs"], two["byKind"]) == (0, 0, None, {})


def test_the_handler_asks_no_other_machine(rig, monkeypatch):
    import urllib.request
    c, _ = rig

    def refuse(*a, **kw):
        raise AssertionError("health made a network call")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    assert c.get("/arke/health").status_code == 200
    assert c.get("/health").status_code == 200


def test_forwarded_calls_are_counted_and_arkes_own_503_is_not(rig):
    from arke import gen, relay
    c, url = rig
    gen.refresh()
    assert c.post("/forge-neo/sdapi/v1/txt2img", content=b"{}").status_code == 200
    assert c.post("/forge-neo/sdapi/v1/boom", content=b"{}").status_code == 500      # upstream 5xx
    assert c.get("/forge-neo/sdapi/v1/options").status_code == 200                   # GET: not counted
    assert c.post("/gen/video/pick/prompt", content=b"{}").status_code == 200
    assert c.get("/gen/video/on/v1/history").status_code == 200                      # GET: not counted
    assert relay._lock_for("box-a").acquire(blocking=False)
    try:
        r = c.post("/forge-neo/sdapi/v1/txt2img", content=b"{}")
        assert (r.status_code, r.json()["reason"]) == (503, "busy")                  # Arke's own
    finally:
        relay._lock_for("box-a").release()
    assert c.post("/servers/active", json={"name": "gone"}).status_code == 200
    r = c.post("/forge-neo/sdapi/v1/extra-single-image", content=b"{}")              # no answer
    assert (r.status_code, r.json()["reason"]) == (503, "backend_down")

    h = c.get("/arke/health").json()
    two = h["last2h"]
    assert (two["processed"], two["failed"]) == (4, 2)
    assert two["byKind"]["forge"]["processed"] == 3 and two["byKind"]["forge"]["failed"] == 2
    assert two["byKind"]["video"] == {"processed": 1, "failed": 0,
                                      "meanMs": two["byKind"]["video"]["meanMs"]}
    assert set(two["byKind"]["forge"]) == {"processed", "failed", "meanMs"}
    assert sum(two["processedBuckets"]) == 4 and sum(two["failedBuckets"]) == 2
    assert two["processedBuckets"][-1] == 4
    assert two["meanMs"] > 0 and two["maxMs"] >= two["p95Ms"] >= 0

    rows = {r["name"]: r for r in h["renderServers"]}
    assert rows["box-a"]["reachable"] is True and rows["box-a"]["lastStatus"] == 200
    assert rows["box-a"]["lastAnswerAt"].endswith("Z") and rows["box-a"]["url"] == url
    assert rows["gone"]["reachable"] is False and "URLError" in rows["gone"]["lastError"]
    assert h["anyReachable"] is True
    assert h["upstreamLastAnswer"]["forge/box-a"]["status"] == "up"
    assert h["upstreamLastAnswer"]["forge/gone"]["status"] == "down"
    assert h["upstreamLastAnswer"]["video/v1"] == {
        "status": "up", "asOf": h["upstreamLastAnswer"]["video/v1"]["asOf"], "httpStatus": 200}
    assert h["lastUpstreamAnswerAt"] is not None
    assert h["gen"] == {"video": {"available": True, "forward": True, "servers": 1, "up": 1}}


def test_the_poller_fills_in_servers_that_get_no_traffic(rig):
    from arke import telemetry
    c, _ = rig
    with ThreadPoolExecutor(max_workers=2) as pool:
        telemetry.poll_once(pool)
    h = c.get("/arke/health").json()
    assert h["upstreamLastAnswer"]["forge/box-a"]["status"] == "up"
    assert h["upstreamLastAnswer"]["forge/gone"]["status"] == "down"
    assert h["anyReachable"] is True
    assert h["last2h"]["processed"] == 0                 # a probe is not a forwarded call


def test_the_poller_is_off_without_static_servers_or_when_disabled(monkeypatch):
    from arke import config, telemetry
    monkeypatch.undo()                                   # restore the real telemetry.start
    monkeypatch.setattr(telemetry, "_thread", None)
    started = []
    monkeypatch.setattr(telemetry.threading, "Thread",
                        lambda **kw: type("T", (), {"start": lambda self: started.append(kw["name"])})())
    monkeypatch.setattr(config, "_cache", {"render_servers": {}})
    telemetry.start()
    monkeypatch.setattr(config, "_cache", {"render_servers": {"a": "http://192.0.2.10:7860"},
                                            "health": {"probe_seconds": 0}})
    telemetry.start()
    assert started == []
    monkeypatch.setattr(config, "_cache", {"render_servers": {"a": "http://192.0.2.10:7860"}})
    telemetry.start()
    assert started == ["arke-health"]


def test_last2h_ring_with_a_fake_clock():
    from arke.telemetry import Last2h
    ring = Last2h()
    t0 = 1_000_000 * 300
    ring.record("forge", True, 100.0, now=t0)
    ring.record("forge", False, 300.0, now=t0 + 10)
    ring.record("video", True, 50.0, now=t0 + 300)
    snap = ring.snapshot(now=t0 + 300)
    assert (snap["processed"], snap["failed"], snap["meanMs"]) == (3, 1, 150.0)
    assert snap["maxMs"] == 300.0 and snap["p95Ms"] == 300.0
    assert snap["processedBuckets"][-2:] == [2, 1] and snap["failedBuckets"][-2:] == [1, 0]
    assert snap["bucketStartEpoch"] == t0 + 300 - 23 * 300
    assert snap["byKind"] == {"forge": {"processed": 2, "failed": 1, "meanMs": 200.0},
                              "video": {"processed": 1, "failed": 0, "meanMs": 50.0}}
    # two hours later the first bucket has left the window; the slot is reused cleanly
    later = ring.snapshot(now=t0 + 24 * 300)
    assert (later["processed"], later["byKind"]) == (1, {"video": {"processed": 1, "failed": 0, "meanMs": 50.0}})
    ring.record("forge", True, 10.0, now=t0 + 24 * 300)
    assert ring.snapshot(now=t0 + 24 * 300)["processed"] == 2
    assert ring.snapshot(now=t0 + 48 * 300)["processed"] == 0


def test_status_summary_reads_the_health_body(rig):
    from arke import daemon
    c, url = rig
    c.post("/forge-neo/sdapi/v1/txt2img", content=b"{}")
    text = daemon.summary(c.get("/arke/health").json())
    assert "running, pid" in text and "auth     permissive" in text
    assert "packaged defaults only" in text
    assert f"active   box-a ({url})" in text
    assert "server   box-a  answering" in text and "server   gone  not yet asked" in text
    assert "gen      video  0/0 servers up" in text       # the probe has not run yet
    assert "last 2h  1 forwarded, 0 failed" in text
