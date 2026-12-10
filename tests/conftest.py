"""Every test runs against temporary config and state directories and a temporary
working directory, never the real ones."""
import pytest


@pytest.fixture(autouse=True)
def _isolated_dirs(tmp_path_factory, monkeypatch):
    from arke import config, relay, telemetry
    root = tmp_path_factory.mktemp("arke")
    (root / "cwd").mkdir()
    monkeypatch.chdir(root / "cwd")
    monkeypatch.setenv("HOME", str(root / "home"))
    monkeypatch.delenv("ARKE_CONFIG", raising=False)
    monkeypatch.delenv("SUBTEXTURE_AUTH_MODE", raising=False)
    monkeypatch.delenv("SUBTEXTURE_IDENTITY_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
    monkeypatch.setenv("SUBTEXTURE_CONFIG_DIR", str(root / "config" / "subtexture"))
    monkeypatch.setenv("SUBTEXTURE_STATE_DIR", str(root / "state" / "subtexture"))
    held = config._cache, config._source
    if config._cache is None:
        config.load(force=True)
    relay._active, relay._active_loaded = None, False
    telemetry.reset()
    # A fresh gate, so no test sees another's cached auth mode or key list.
    from arke import server, subtexture_auth
    monkeypatch.setattr(server, "gate", subtexture_auth.Gate())
    # No background probing of render servers from a test; tests call poll_once().
    monkeypatch.setattr(telemetry, "start", lambda: None)
    yield
    config._cache, config._source = held
    relay._active, relay._active_loaded = None, False
