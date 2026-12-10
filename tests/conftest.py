"""Every test runs against temporary config and state directories, never the real
ones in the home directory."""
import pytest


@pytest.fixture(autouse=True)
def _isolated_dirs(tmp_path_factory, monkeypatch):
    from arke import config
    root = tmp_path_factory.mktemp("arke")
    monkeypatch.setenv("ARKE_CONFIG", str(root / "absent-config.yml"))
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
    monkeypatch.setenv("HOME", str(root / "home"))
    held = config._cache
    if held is None:
        config.load(force=True)
    yield
    config._cache = held
