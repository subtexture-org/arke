"""`arke config show` and `arke config check`: what is in effect, which file set it,
and what is wrong with it. Both read files only."""
import json

import pytest


def _use(tmp_path, monkeypatch, text):
    from arke import config
    path = tmp_path / "config.toml"
    path.write_text(text)
    monkeypatch.setenv("ARKE_CONFIG", str(path))
    config.load(force=True)
    return path


def _found(tmp_path, monkeypatch, text):
    from arke import configcheck
    _use(tmp_path, monkeypatch, text)
    return [(p["level"], p["key"]) for p in configcheck.check()]


def test_no_file_at_all_has_no_problems():
    from arke import config, configcheck
    config.load(force=True)
    assert configcheck.check() == []
    assert configcheck.show()["files"]["own"] is None


def test_show_names_the_file_and_what_it_set(tmp_path, monkeypatch):
    from arke import configcheck
    path = _use(tmp_path, monkeypatch, 'active = "box"\n[render_servers]\nbox = "http://box.example:7860"\n')
    doc = configcheck.show()
    assert doc["files"]["own"] == str(path)
    assert doc["values"]["render_servers.box"] == "http://box.example:7860"
    assert doc["values"]["server.port"] == 7407
    assert doc["setBy"] == {"active": "own file", "render_servers.box": "own file"}
    assert doc["chosen"] == {}


def test_a_misspelled_top_level_key_is_a_warning(tmp_path, monkeypatch):
    assert _found(tmp_path, monkeypatch, '[render_server]\nbox = "http://box.example:7860"\n') == [
        ("warning", "render_server")]


def test_an_address_that_is_not_a_url_and_a_bad_port_are_errors(tmp_path, monkeypatch):
    assert _found(tmp_path, monkeypatch,
                  '[server]\nport = "7407"\n[render_servers]\nbox = "box.example:7860"\n') == [
        ("error", "render_servers.box"), ("error", "server.port")]


def test_active_must_name_a_render_server(tmp_path, monkeypatch):
    assert _found(tmp_path, monkeypatch, 'active = "gone"\n') == [("error", "active")]
    assert _found(tmp_path, monkeypatch,
                  'active = "gone"\n[render_discovery.tailscale]\ntag = "tag:x"\n') == [
        ("warning", "active")]


def test_a_machine_with_no_way_to_reach_it_is_an_error(tmp_path, monkeypatch):
    found = _found(tmp_path, monkeypatch, '''
[machines.box.uses.pictures]
start = "a"
stop = "b"
probe = "http://box.example:7860/"
render_server = "box"
''')
    assert found == [("error", "machines.box"), ("error", "machines.box.uses.pictures.render_server")]


def test_a_clip_server_must_name_a_server_and_a_real_machine_use(tmp_path, monkeypatch):
    found = _found(tmp_path, monkeypatch, '''
[gen.kinds.video.servers.empty]
[gen.kinds.video.servers.tied]
url = "http://box.example:8188"
when = { machine = "box", use = "clips" }
''')
    assert found == [("error", "gen.kinds.video.servers.empty"),
                     ("error", "gen.kinds.video.servers.tied.when")]


def test_rented_groups_need_their_account_and_a_key_file(tmp_path, monkeypatch):
    assert _found(tmp_path, monkeypatch, '[rented_groups]\norg = "o"\n') == [("error", "rented_groups")]
    assert _found(tmp_path, monkeypatch,
                  '[rented_groups]\norg = "o"\nproject = "p"\napi_key_file = "absent-key"\n') == [
        ("warning", "rented_groups.api_key_file")]


def test_a_file_that_does_not_parse_is_one_error(tmp_path, monkeypatch):
    from arke import config, configcheck
    path = tmp_path / "config.toml"
    path.write_text("active = \n")
    monkeypatch.setenv("ARKE_CONFIG", str(path))
    config._cache = None
    found = configcheck.check()
    assert len(found) == 1 and found[0]["level"] == "error" and "cannot be read" in found[0]["text"]


def test_the_arke_command_reaches_both_and_sets_the_exit_code(tmp_path, monkeypatch, capsys):
    from arke import cli
    _use(tmp_path, monkeypatch, '[render_servers]\nbox = "http://box.example:7860"\n')
    for argv, code in ((["config", "check"], 0), (["config", "show", "--json"], 0)):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert e.value.code == code
    assert json.loads(capsys.readouterr().out.split("\n", 1)[1])["values"]["render_servers.box"]
    _use(tmp_path, monkeypatch, 'active = "gone"\nextra = 1\n')
    with pytest.raises(SystemExit) as e:
        cli.main(["config", "check"])
    out = capsys.readouterr().out
    assert e.value.code == 1 and "1 error(s), 1 warning(s)" in out and "error:    active" in out
