"""The shared helpers: the body parser, credentials, the tailnet reader, the Salad
client."""
import base64
import json

import pytest


def test_job_shape_reads_a_json_object_and_nothing_else():
    from arke import relay
    assert relay.job_shape(b'{"batch_size": 2, "n_iter": 3, "steps": 8, "width": 64, "height": 32}') == {
        "images": 6, "batch_size": 2, "n_iter": 3, "steps": 8, "width": 64, "height": 32}
    assert relay.job_shape(b"{}")["images"] == 1
    assert relay.job_shape(b"")["images"] == 1
    for bad in (b"[1, 2]", b'"text"', b"7", b"null", b"not json", b'{"batch_size": "x"}',
                b'{"batch_size": [2]}'):
        assert relay.job_shape(bad) is None, bad


def test_a_json_array_body_is_forwarded_not_a_bare_500(monkeypatch):
    """With a capped server in the pool the body is read to size the job. A body that
    is a JSON array is unsized: no capped server takes it, and the answer is Arke's
    own busy 503 with its origin, not an unhandled exception."""
    from fastapi.testclient import TestClient
    from arke import config, relay, server
    monkeypatch.setattr(config, "_cache", {
        "render_servers": {"box-a": "http://192.0.2.10:7860"}, "active": "box-a",
        "render_server_limits": {"box-a": {"max_batch": 4}}})
    monkeypatch.setattr(relay, "_backend_locks", {})
    with TestClient(server.app) as c:
        r = c.post("/forge-neo/sdapi/v1/txt2img", content=b"[1, 2, 3]")
        assert r.status_code == 503
        assert r.json()["origin"] == "arke" and r.json()["reason"] == "busy"
        assert c.post("/servers/active", content=b"[1]").status_code == 422


def test_read_secret_and_basic_auth(tmp_path):
    from arke.credentials import basic_auth, read_secret
    f = tmp_path / "cred"
    f.write_text("user:pw\n")
    assert read_secret(f) == "user:pw"
    assert read_secret(tmp_path / "absent") is None
    assert read_secret(None) is None and read_secret("") is None
    (tmp_path / "empty").write_text("\n")
    assert read_secret(tmp_path / "empty") is None
    assert basic_auth("user:pw") == {
        "Authorization": "Basic " + base64.b64encode(b"user:pw").decode()}
    assert basic_auth(None) == {} and basic_auth("") == {}


def test_a_missing_auth_file_marks_only_that_server_down(tmp_path, monkeypatch):
    from arke import config, gen
    probed = []

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b"{}"

    def fake_urlopen(req, timeout=None):
        probed.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(gen.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(config, "_cache", {"gen": {"kinds": {
        "vid": {"probe_path": "/queue", "servers": {
            "locked": {"url": "http://192.0.2.20:8188", "auth_file": str(tmp_path / "absent")},
            "open": {"url": "http://192.0.2.21:8188"}}},
        "pic": {"probe_path": "/queue", "servers": {"one": {"url": "http://192.0.2.22:8188"}}},
    }}})
    monkeypatch.setattr(gen, "_table", {})
    gen.refresh()
    vid = gen.snapshot("vid")["servers"]
    assert vid["locked"]["up"] is False
    assert vid["locked"]["error"] == f"no credential at {tmp_path / 'absent'}"
    assert vid["open"]["up"] is True
    assert gen.snapshot("pic")["servers"]["one"]["up"] is True
    assert probed == ["http://192.0.2.21:8188/queue", "http://192.0.2.22:8188/queue"]
    assert gen.pick("vid") == "open"


STATUS = {"Peer": {
    "a": {"HostName": "node-1", "TailscaleIPs": ["192.0.2.1", "fd7a::1"], "Online": True,
          "Tags": ["tag:x"], "LastHandshake": "2"},
    "b": {"HostName": "node-1", "TailscaleIPs": ["192.0.2.2"], "Online": False, "Tags": ["tag:x"]},
    "c": {"HostName": "node-1", "TailscaleIPs": ["192.0.2.3"], "Online": True,
          "Tags": ["tag:x"], "LastHandshake": "1"},
    "d": {"HostName": "", "DNSName": "node-2.example.ts.net.", "TailscaleIPs": ["192.0.2.4"],
          "Online": False},
    "e": {"HostName": "v6", "TailscaleIPs": ["fd7a::9"], "Online": True},
}}


def test_tailnet_peers_one_entry_per_hostname():
    from arke import tailnet
    assert tailnet.peers(STATUS) == [
        {"host": "node-1", "ipv4": "192.0.2.1", "tags": ["tag:x"], "online": True, "handshake": "2"},
        {"host": "node-2", "ipv4": "192.0.2.4", "tags": [], "online": False, "handshake": ""},
    ]
    assert tailnet.peers({}) == []


def test_both_readers_filter_the_same_peer_list():
    from arke import discovery, gen
    assert discovery.parse_peers(STATUS, tag="tag:x", port=8000) == {"node-1": {
        "url": "http://192.0.2.1:8000", "ip": "192.0.2.1", "tags": ["tag:x"],
        "online": True, "ready": False, "error": None}}
    assert gen._tailscale_peers({"hostname_prefix": "node-", "port": 9}, STATUS) == {
        "node-1": "http://192.0.2.1:9"}


@pytest.mark.parametrize("cfg,want", [
    ({}, "tailscale"),
    ({"gen": {"tailscale_bin": "/opt/c"}}, "/opt/c"),
    ({"gen": {"tailscale_bin": "/opt/c"}, "render_discovery": {"tailscale": {"bin": "/opt/b"}}}, "/opt/b"),
    ({"tailscale_bin": "/opt/a", "gen": {"tailscale_bin": "/opt/c"},
      "render_discovery": {"tailscale": {"bin": "/opt/b"}}}, "/opt/a"),
])
def test_one_key_names_the_tailscale_binary(monkeypatch, cfg, want):
    from arke import config, tailnet
    monkeypatch.setattr(config, "_cache", cfg)
    assert tailnet.binary() == want


def test_tailnet_status_runs_the_configured_binary(monkeypatch):
    from arke import config, tailnet
    monkeypatch.setattr(config, "_cache", {"tailscale_bin": "/opt/ts"})
    seen = []

    class _Out:
        returncode, stdout, stderr = 0, '{"Peer": {}}', ""

    monkeypatch.setattr(tailnet.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or _Out())
    assert tailnet.status() == {"Peer": {}}
    assert seen == [["/opt/ts", "status", "--json"]]
    _Out.returncode, _Out.stderr = 1, "daemon not running"
    with pytest.raises(RuntimeError, match="daemon not running"):
        tailnet.status()


def test_salad_client_builds_every_url_with_one_user_agent(monkeypatch, tmp_path):
    from arke import salad
    seen = []

    class _Resp:
        def __init__(self, doc): self.doc = doc
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(self.doc).encode()

    def fake_urlopen(req, timeout=None):
        seen.append((req.full_url, req.get_header("Salad-api-key"), req.get_header("User-agent")))
        return _Resp({"items": [{"name": "g1"}], "instances": [{"machine_id": "m1"}]})

    monkeypatch.setattr(salad.urllib.request, "urlopen", fake_urlopen)
    key_file = tmp_path / "key"
    key_file.write_text("k-123\n")
    key = salad.read_key(key_file)
    assert salad.groups("example-org", "example-project", key) == [{"name": "g1"}]
    assert salad.instances("example-org", "example-project", "g1", key) == [{"machine_id": "m1"}]
    assert salad.gpu_classes("example-org", key) == [{"name": "g1"}]
    base = "https://api.salad.com/api/public/organizations/example-org"
    assert seen == [
        (f"{base}/projects/example-project/containers", "k-123", "arke"),
        (f"{base}/projects/example-project/containers/g1/instances", "k-123", "arke"),
        (f"{base}/gpu-classes", "k-123", "arke"),
    ]
    with pytest.raises(RuntimeError, match="no Salad API key"):
        salad.read_key(tmp_path / "absent")


def test_fleet_sampler_writes_an_error_row_when_the_key_is_missing(tmp_path):
    from arke import fleet_sampler
    rows = fleet_sampler.sample({"org": "example-org", "project": "example-project",
                                 "api_key_file": str(tmp_path / "absent")})
    assert len(rows) == 1 and rows[0][3] == "error:RuntimeError"


def test_a_kind_named_forge_is_listed_once(monkeypatch):
    from fastapi.testclient import TestClient
    from arke import gen, server
    monkeypatch.setattr(gen, "kinds", lambda: {"forge": {}, "video": {}})
    caps = TestClient(server.app).get("/arke/health").json()["configuredCapabilities"]
    assert caps.count("forge") <= 1 and caps == sorted(caps)


def test_a_kind_without_a_probe_path_says_so():
    from arke import gen
    row = gen._probe({}, {"url": "http://192.0.2.1:1", "info": {}, "auth": {}})
    assert row["up"] is False and "probe_path" in row["error"] and "KeyError" not in row["error"]


def test_restart_passes_its_timeout_to_stop_and_start(monkeypatch):
    import pytest
    from arke import cli, daemon
    seen = {}
    monkeypatch.setattr(daemon, "stop", lambda s=None: seen.setdefault("stop", s) and 0)
    monkeypatch.setattr(daemon, "start", lambda s=None: seen.setdefault("start", s) and 0)
    with pytest.raises(SystemExit):
        cli.main(["daemon", "restart", "--timeout", "7"])
    assert seen == {"stop": 7.0, "start": 7.0}
