"""The HTTP surface, through FastAPI's test client; no upstream is contacted."""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    from arke import config, relay, server
    monkeypatch.setattr(config, "_cache", {
        "render_servers": {"box-a": "http://192.0.2.10:7860"}, "active": "box-a"})
    monkeypatch.setattr(relay, "_backend_locks", {})
    with TestClient(server.app) as c:
        yield c


def test_health_and_servers_carry_no_capacity_field(client):
    h = client.get("/health").json()
    assert h["ok"] is True and h["service"] == "arke"
    assert h["active"] == "box-a" and h["active_url"] == "http://192.0.2.10:7860"
    assert h["servers"] == ["box-a"] and h["pool"] == ["box-a"]
    assert h["busy"] == {"box-a": False}
    assert set(h["discovered"]) == {"peers", "age_s", "stale", "error"}
    assert "capacity" not in h and "capacity_by_class" not in h
    s = client.get("/servers").json()
    assert s["servers"] == {"box-a": "http://192.0.2.10:7860"}
    assert "capacity" not in s


def test_pool_ceiling_is_one_job_per_backend(monkeypatch):
    from arke import relay
    monkeypatch.setattr(relay, "pool_names", lambda: ["a", "b", "c"])
    monkeypatch.setattr(relay, "_backend_locks", {})
    assert relay.pool_ceiling() == {"max_in_flight": 3, "current_in_flight": 0}
    assert relay._lock_for("b").acquire(blocking=False)
    assert relay.pool_ceiling() == {"max_in_flight": 3, "current_in_flight": 1}


def test_unknown_order_warns_once_and_means_best_fit(monkeypatch, capsys):
    from arke import config, relay
    monkeypatch.setattr(config, "_cache", {"render_pool": {"order": "quickest"}})
    monkeypatch.setattr(relay, "pool_names", lambda: ["big", "small"])
    monkeypatch.setattr(relay, "server_max_batch", lambda n: {"big": 6, "small": 1}[n])
    monkeypatch.setattr(relay, "_order_warned", False)
    assert relay._dispatch_order() == ["small", "big"]
    assert relay._dispatch_order() == ["small", "big"]
    assert capsys.readouterr().err.count("unknown render_pool.order 'quickest'") == 1


def test_the_old_best_fit_boolean_is_no_longer_read(monkeypatch):
    from arke import config, relay
    monkeypatch.setattr(config, "_cache", {"render_pool": {"best_fit": False}})
    monkeypatch.setattr(relay, "pool_names", lambda: ["big", "small"])
    monkeypatch.setattr(relay, "server_max_batch", lambda n: {"big": 6, "small": 1}[n])
    assert relay._dispatch_order() == ["small", "big"]


# ── the wire existing callers depend on, against a stand-in render server ──────────
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@pytest.fixture
def upstream():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _handle(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            status = 418 if self.path.startswith("/teapot") else 200
            out = json.dumps({"method": self.command, "path": self.path,
                              "body": body.decode("latin-1")}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/x-stub")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        do_GET = do_POST = do_PUT = do_DELETE = _handle

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def wired(monkeypatch, upstream):
    from arke import config, relay, server
    dead = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    dead_url = f"http://127.0.0.1:{dead.server_address[1]}"
    dead.server_close()
    monkeypatch.setattr(config, "_cache", {
        "render_servers": {"box-a": upstream, "gone": dead_url}, "active": "box-a",
        "timeouts": {"read_s": 5}})
    monkeypatch.setattr(relay, "_backend_locks", {})
    with TestClient(server.app) as c:
        yield c


def test_forge_neo_relays_method_path_query_body_status_and_type(wired):
    r = wired.get("/forge-neo/sdapi/v1/options?a=1&b=%20")
    assert r.status_code == 200 and r.headers["content-type"] == "application/x-stub"
    assert r.json() == {"method": "GET", "path": "/sdapi/v1/options?a=1&b=%20", "body": ""}
    raw = b'{"prompt": "x",  "batch_size": 2}'
    r = wired.post("/forge-neo/sdapi/v1/txt2img", content=raw,
                   headers={"content-type": "application/json"})
    assert r.json() == {"method": "POST", "path": "/sdapi/v1/txt2img", "body": raw.decode()}
    assert wired.get("/forge-neo/teapot").status_code == 418
    assert wired.request("PATCH", "/forge-neo/x").status_code == 405


def test_busy_and_backend_down_bodies_keep_their_fields(wired):
    from arke import relay
    assert relay._lock_for("box-a").acquire(blocking=False)
    try:
        r = wired.post("/forge-neo/sdapi/v1/txt2img", content=b"{}")
        body = r.json()
        assert r.status_code == 503
        assert (body["origin"], body["reason"], body["scope"]) == ("arke", "busy", "fleet")
        assert body["busy"] == {"box-a": True}
        assert body["fleet"] == {"max_in_flight": 1, "current_in_flight": 1}
        assert body["capacity_by_class"] == {"unlimited": {"free": 0, "busy": 1, "backends": ["box-a"]}}
    finally:
        relay._lock_for("box-a").release()
    assert wired.post("/servers/active", json={"name": "gone"}).status_code == 200
    r = wired.get("/forge-neo/sdapi/v1/options")
    body = r.json()
    assert r.status_code == 503
    assert (body["origin"], body["reason"], body["scope"]) == ("arke", "backend_down", "fleet")
    r = wired.post("/forge-neo/sdapi/v1/txt2img", content=b"{}")
    assert (r.status_code, r.json()["reason"]) == (503, "backend_down")
    assert relay.pool_busy() == {"gone": False}                 # the lock was released


def test_configured_capabilities_name_forge_once(monkeypatch):
    """A gen kind named forge (a listing) and a render server both mean forge; health
    lists it once."""
    from arke import gen, server
    monkeypatch.setattr(gen, "kinds", lambda: {"forge": {}, "ltx": {}})
    assert server._capabilities(True) == ["forge", "ltx"]
    assert server._capabilities(False) == ["forge", "ltx"]


def test_a_gen_kind_without_probe_path_probes_the_root(monkeypatch):
    """probe_path is optional: with none set, the probe asks for /."""
    from arke import gen
    seen = []

    class _R:
        status = 200
        def read(self): return b"{}"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(gen.urllib.request, "urlopen",
                        lambda req, timeout=None: seen.append(req.full_url) or _R())
    row = gen._probe({}, {"url": "http://127.0.0.1:9", "auth": {}, "info": {}})
    assert row["up"] and seen == ["http://127.0.0.1:9/"]


def test_arke_start_is_daemon_start():
    """`arke start` detaches like `iris start`."""
    from arke import cli
    assert cli._parser().parse_args(["start"]).action == "start"
