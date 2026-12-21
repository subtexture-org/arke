"""server.<name>.pool: a toggle per configured render server that puts it in the
pool or takes it out, kept in the state directory and never in the config file."""
import pytest


@pytest.fixture
def two(tmp_path, monkeypatch):
    from arke import config
    path = tmp_path / "config.toml"
    path.write_text('active = "a"\n[render_servers]\na = "http://a.example:7860"\n'
                    'b = "http://b.example:7860"\n[render_pool]\nenabled = ["a"]\n')
    monkeypatch.setenv("ARKE_CONFIG", str(path))
    config.load(force=True)
    return path


def _entry(name):
    from arke import controls
    return {e["id"]: e for e in controls.entries(True, None)}[f"server.{name}.pool"]


def test_each_configured_server_has_a_toggle_that_follows_the_config(two):
    a, b = _entry("a"), _entry("b")
    assert (a["kind"], a["value"], a["source"]) == ("toggle", True, "own file")
    assert (b["value"], b["source"]) == (False, "default")
    assert "only server" in a["confirm"] and b["confirm"] is None


def test_turning_one_on_and_off_changes_the_pool_and_not_the_config(two):
    from arke import controls, relay
    before = two.read_text()
    e = controls.change("server.b.pool", {"value": True, "version": _entry("b")["version"]})
    assert e["value"] is True and e["source"] == "control" and e["changedAt"]
    assert relay.pool_names() == ["a", "b"] and _entry("a")["confirm"] is None
    controls.change("server.a.pool", {"value": False})
    assert relay.pool_names() == ["b"]
    assert two.read_text() == before


def test_taking_the_last_server_out_leaves_an_empty_pool(two):
    from arke import controls, relay
    controls.change("server.a.pool", {"value": False})
    assert relay.pool_names() == [] and _entry("a")["value"] is False


def test_reset_gives_the_choice_back_to_the_config(two):
    from arke import controls, relay
    controls.change("server.a.pool", {"value": False})
    e = controls.change("server.a.pool", {"reset": True})
    assert e["value"] is True and e["source"] == "own file" and relay.pool_names() == ["a"]


def test_a_value_that_is_not_true_or_false_is_refused(two):
    from arke import controls
    with pytest.raises(controls.Refused) as r:
        controls.change("server.a.pool", {"value": "yes"})
    assert (r.value.status, r.value.error) == (422, "bad_value")


def test_a_choice_for_a_server_the_config_dropped_is_ignored(two, monkeypatch):
    from arke import config, controls, relay
    controls.change("server.b.pool", {"value": True})
    two.write_text('active = "a"\n[render_servers]\na = "http://a.example:7860"\n')
    config.load(force=True)
    assert relay.pool_names() == ["a"] and relay.pool_choices() == {}
