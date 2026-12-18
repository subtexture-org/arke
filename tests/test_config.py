"""Config lookup, neutral defaults, the port, and the active-server state file."""
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A clean home and working directory; returns the home."""
    from arke import config, relay
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(home))
    for var in ("ARKE_CONFIG", "SUBTEXTURE_CONFIG_DIR", "SUBTEXTURE_STATE_DIR",
                "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(config, "_cache", None)
    monkeypatch.setattr(config, "_source", None)
    monkeypatch.setattr(relay, "_active_loaded", False)
    monkeypatch.setattr(relay, "_active", None)
    return home


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_packaged_defaults_name_no_machine(env):
    from arke import config
    cfg = config.load(force=True)
    assert config.source() is None
    assert cfg["server"] == {"bind": "127.0.0.1"}
    assert config.port() == 7407
    assert cfg["render_servers"] == {} and cfg["active"] == ""
    assert cfg["gen"]["kinds"] == {}
    assert cfg["fleet_sampler"] == {"enabled": False}
    assert "render_discovery" not in cfg and "render_pool" not in cfg
    assert not re.search(r"https?://|\.local|\d+\.\d+\.\d+\.\d+",
                         (REPO / "src/arke/arke.default.toml").read_text().replace("127.0.0.1", ""))
    assert config.config_file() == env / ".config/subtexture/arke/config.toml"


def test_lookup_order_first_file_wins(env, tmp_path, monkeypatch):
    from arke import config
    def now():
        config.load(force=True)
        return config.source(), config.get("active")

    legacy = _write(env / ".config/arke/arke.yml", "active: legacy\n")
    assert now() == (legacy, "legacy")
    standalone = _write(env / ".config/arke/config.toml", 'active = "standalone"\n')
    assert now() == (standalone, "standalone")
    stack = _write(env / ".config/subtexture/arke/config.toml", 'active = "stack"\n')
    assert now() == (stack, "stack")
    sub = tmp_path / "sub"
    monkeypatch.setenv("SUBTEXTURE_CONFIG_DIR", str(sub))
    assert now() == (stack, "stack")                    # the variable's file does not exist yet
    in_sub = _write(sub / "arke/config.toml", 'active = "sub"\n')
    assert now() == (in_sub, "sub")
    assert config.suggested_path() == in_sub
    cwd = _write(Path.cwd() / "arke.yml", "active: cwd\n")
    assert now() == (cwd, "cwd")
    explicit = _write(tmp_path / "explicit.toml", 'active = "explicit"\n')
    monkeypatch.setenv("ARKE_CONFIG", str(explicit))
    assert now() == (explicit, "explicit")
    monkeypatch.setenv("ARKE_CONFIG", str(_write(tmp_path / "explicit.yml", "active: yaml\n")))
    assert now()[1] == "yaml"


def test_a_missing_arke_config_falls_through_with_a_warning(env, tmp_path, monkeypatch, capsys):
    from arke import config
    monkeypatch.setenv("ARKE_CONFIG", str(tmp_path / "nope.toml"))
    config.load(force=True)
    assert config.source() is None
    assert "nope.toml, which is not a file" in capsys.readouterr().err


def test_the_user_file_is_the_whole_server_list_and_partial_tables_merge(env):
    from arke import config
    _write(env / ".config/subtexture/arke/config.toml", '''
active = "mine"
[render_servers]
mine = "http://192.0.2.10:7860"
[gen]
forward_timeout_s = 900
[gen.kinds.video]
probe_path = "/queue"
''')
    cfg = config.load(force=True)
    assert cfg["render_servers"] == {"mine": "http://192.0.2.10:7860"}
    assert cfg["gen"]["forward_timeout_s"] == 900 and cfg["gen"]["probe_seconds"] == 15
    assert list(cfg["gen"]["kinds"]) == ["video"]
    assert cfg["server"]["bind"] == "127.0.0.1" and cfg["timeouts"]["read_s"] == 15


def test_port_own_config_then_global_ports_then_7407(env, capsys):
    from arke import config
    config.load(force=True)
    glob = _write(env / ".config/subtexture/config.toml", 'auth_mode = "permissive"\n[ports]\narke = 4242\n')
    assert config.port() == 4242
    _write(env / ".config/subtexture/arke/config.toml", "[server]\nport = 5151\n")
    config.load(force=True)
    assert config.port() == 5151
    (env / ".config/subtexture/arke/config.toml").unlink()
    config.load(force=True)
    glob.write_text("[ports\n")
    assert config.port() == 7407
    assert "cannot read [ports]" in capsys.readouterr().err


def test_example_config_parses_and_uses_only_placeholders():
    import tomllib
    text = (REPO / "config.example.toml").read_text()
    assert tomllib.loads(text) == {}                    # everything is commented out
    live = "\n".join(line[1:] if re.match(r"#[^ #\n]", line) else line
                     for line in text.splitlines())
    doc = tomllib.loads(live)
    assert {"active", "tailscale_bin", "server", "render_servers", "render_pool",
            "render_server_headers", "render_server_limits", "timeouts", "health", "render_discovery",
            "fleet_sampler", "gen"} <= set(doc)
    for host in re.findall(r"https?://([^:/\"]+)", text):
        assert host.endswith(".example") or host.startswith("192.0.2."), host


@pytest.fixture
def client(env):
    from arke import server
    with TestClient(server.app) as c:
        yield c


def test_nothing_configured_renders_answer_503_unconfigured(client, env):
    for method, path in (("POST", "/forge-neo/sdapi/v1/txt2img"), ("GET", "/forge-neo/sdapi/v1/options"),
                         ("POST", "/forge-neo/sdapi/v1/extra-single-image")):
        r = client.request(method, path, content=b"{}")
        body = r.json()
        assert r.status_code == 503, path
        assert body["origin"] == "arke" and body["reason"] == "unconfigured" and body["scope"] == "fleet"
        want = str(env / ".config/subtexture/arke/config.toml")
        assert body["config"] == want and want in body["error"]
    h = client.get("/health").json()
    assert h["ok"] is True and h["active"] == "" and h["servers"] == [] and h["pool"] == []
    assert client.get("/gen").json() == {"kinds": {}}


def test_servers_but_no_active_is_unconfigured_too(env):
    from arke import config, server
    _write(env / ".config/subtexture/arke/config.toml",
           '[render_servers]\nbox-a = "http://192.0.2.10:7860"\n')
    config.load(force=True)
    with TestClient(server.app) as c:
        for method, path in (("GET", "/forge-neo/sdapi/v1/options"),
                             ("POST", "/forge-neo/sdapi/v1/txt2img")):
            r = c.request(method, path, content=b"{}")
            assert (r.status_code, r.json()["reason"]) == (503, "unconfigured"), path


def test_switching_active_writes_state_not_config(env):
    from arke import config, paths, relay, server
    cfg_path = _write(env / ".config/subtexture/arke/config.toml", '''# my notes stay
active = "box-a"   # a comment

[render_servers]
box-a = "http://192.0.2.10:7860"
box-b = "http://192.0.2.11:7860"
''')
    before = cfg_path.read_bytes()
    config.load(force=True)
    with TestClient(server.app) as c:
        assert c.get("/health").json()["active"] == "box-a"
        r = c.post("/servers/active", json={"name": "box-b"})
        assert r.status_code == 200
        assert r.json() == {"active": "box-b", "url": "http://192.0.2.11:7860", "persisted": True}
        assert c.get("/health").json()["active"] == "box-b"
        assert c.post("/servers/active", json={"name": "nope"}).status_code == 404
        assert c.post("/servers/active", json={}).status_code == 422
    assert cfg_path.read_bytes() == before
    state = env / ".local/state/subtexture/arke/active.json"
    assert paths.active_file() == state
    doc = json.loads(state.read_text())
    assert doc["active"] == "box-b" and doc["configActive"] == "box-a" and doc["setAt"]
    assert [p.name for p in state.parent.iterdir()] == ["active.json"]   # no temp file left

    # a new process reads the stored choice
    relay._active_loaded, relay._active = False, None
    assert relay.active_name() == "box-b"
    # editing `active` in config is the newer word: the stored choice no longer applies
    cfg_path.write_text(cfg_path.read_text().replace('active = "box-a"', 'active = "box-b"'))
    config.load(force=True)
    relay._active_loaded, relay._active = False, None
    state.write_text(json.dumps({"active": "box-a", "configActive": "box-a"}))
    assert relay.active_name() == "box-b"
    # an unreadable state file is ignored
    state.write_text("{half")
    relay._active_loaded, relay._active = False, None
    assert relay.active_name() == "box-b"


def test_state_dir_follows_the_subtexture_variables(env, tmp_path, monkeypatch):
    from arke import paths
    assert paths.subtexture_config_dir() == env / ".config/subtexture"
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    assert paths.active_file() == tmp_path / "xdg-state/subtexture/arke/active.json"
    assert paths.global_config_file() == tmp_path / "xdg-config/subtexture/config.toml"
    monkeypatch.setenv("SUBTEXTURE_STATE_DIR", str(tmp_path / "st"))
    monkeypatch.setenv("SUBTEXTURE_CONFIG_DIR", str(tmp_path / "cf"))
    assert paths.active_file() == tmp_path / "st/arke/active.json"
    assert paths.global_config_file() == tmp_path / "cf/config.toml"
    monkeypatch.setenv("SUBTEXTURE_STATE_DIR", "")
    assert paths.active_file() == tmp_path / "xdg-state/subtexture/arke/active.json"
