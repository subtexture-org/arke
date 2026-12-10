"""Credentials come from files; inline ones still work and are warned about."""
import base64
import os

import pytest


@pytest.fixture
def secrets(tmp_path, monkeypatch):
    from arke import credentials
    monkeypatch.setenv("SUBTEXTURE_CONFIG_DIR", str(tmp_path / "subtexture"))
    monkeypatch.setattr(credentials, "_warned", set())
    d = tmp_path / "subtexture" / "secrets"
    d.mkdir(parents=True)
    os.chmod(d, 0o700)

    def put(name, text, mode=0o600):
        f = d / name
        f.write_text(text)
        os.chmod(f, mode)
        return f

    return d, put


def _basic(cred: str) -> str:
    return "Basic " + base64.b64encode(cred.encode()).decode()


def test_relative_names_resolve_under_the_secrets_folder(secrets, tmp_path):
    from arke.credentials import read_secret, resolve
    d, put = secrets
    put("node-auth", "user:pw\n")
    assert resolve("node-auth") == d / "node-auth"
    assert read_secret("node-auth") == "user:pw"
    elsewhere = tmp_path / "abs-secret"
    elsewhere.write_text("abs\n")
    os.chmod(elsewhere, 0o600)
    assert resolve(str(elsewhere)) == elsewhere and read_secret(str(elsewhere)) == "abs"
    assert read_secret("absent") is None


def test_a_secret_readable_by_others_is_warned_about_once(secrets, capsys):
    from arke.credentials import read_secret
    d, put = secrets
    put("loose", "s3cret-value\n", mode=0o644)
    put("tight", "other-value\n")
    assert read_secret("loose") == "s3cret-value" and read_secret("loose") == "s3cret-value"
    assert read_secret("tight") == "other-value"
    err = capsys.readouterr().err
    assert err.count("readable by group or others") == 1 and str(d / "loose") in err
    assert "s3cret-value" not in err and "tight" not in err


def test_discovery_reads_its_credential_from_a_file(secrets, monkeypatch, capsys):
    from arke import discovery
    d, put = secrets
    put("node-auth", "user:pw\n")
    put("node-key", "k-123\n")
    monkeypatch.setattr(discovery, "spec", lambda: {
        "api_auth_file": "node-auth", "header_files": {"X-Api-Key": "node-key"},
        "headers": {"X-Plain": "1"}})
    assert discovery.headers() == {"Authorization": _basic("user:pw"), "X-Api-Key": "k-123",
                                   "X-Plain": "1"}
    assert capsys.readouterr().err == ""


def test_inline_credentials_still_work_and_warn_once_without_the_value(secrets, monkeypatch, capsys):
    from arke import config, discovery, relay
    d, _ = secrets
    monkeypatch.setattr(discovery, "spec", lambda: {
        "api_auth": "user:inline-pw", "headers": {"X-Api-Key": "inline-key-value"}})
    for _ in range(3):
        assert discovery.headers() == {"Authorization": _basic("user:inline-pw"),
                                       "X-Api-Key": "inline-key-value"}
    monkeypatch.setattr(config, "_cache", {"render_server_headers": {
        "box-a": {"Authorization": "Bearer inline-token-value", "X-Trace": "on"}}})
    monkeypatch.setattr(discovery, "is_discovered", lambda n: False)
    for _ in range(2):
        assert relay.server_headers("box-a") == {"Authorization": "Bearer inline-token-value",
                                                 "X-Trace": "on"}
    err = capsys.readouterr().err
    assert err.count("render_discovery.tailscale.api_auth holds a credential inline") == 1
    assert "render_discovery.tailscale.api_auth_file" in err
    assert err.count("render_discovery.tailscale.headers.X-Api-Key holds a credential inline") == 1
    assert err.count("render_server_headers.box-a.Authorization holds a credential inline") == 1
    assert "render_server_header_files.box-a.Authorization" in err
    assert "X-Trace" not in err
    assert str(d) in err
    for value in ("inline-pw", "inline-key-value", "inline-token-value"):
        assert value not in err


def test_static_server_credentials_from_files(secrets, monkeypatch, capsys):
    from arke import config, discovery, relay
    d, put = secrets
    put("box-auth", "u:p\n")
    put("box-key", "key-from-file\n")
    monkeypatch.setattr(config, "_cache", {
        "render_server_auth_files": {"box-a": "box-auth", "box-c": "missing-auth"},
        "render_server_header_files": {"box-b": {"X-Api-Key": "box-key", "X-Other": "missing"}}})
    monkeypatch.setattr(discovery, "is_discovered", lambda n: False)
    assert relay.server_headers("box-a") == {"Authorization": _basic("u:p")}
    assert relay.server_headers("box-b") == {"X-Api-Key": "key-from-file"}
    assert relay.server_headers("box-c") == {} and relay.server_headers("box-c") == {}
    assert relay.server_headers("unlisted") == {}
    err = capsys.readouterr().err
    assert err.count(f"no credential at {d / 'missing-auth'}") == 1
    assert err.count(f"no credential at {d / 'missing'} (") == 1
    assert "key-from-file" not in err


def test_gen_auth_file_and_salad_key_resolve_in_the_secrets_folder(secrets):
    from arke import gen, salad
    d, put = secrets
    put("video-auth", "user:pw\n")
    put("salad-key", "k\n")
    assert gen._auth({"auth_file": "video-auth"}) == ({"Authorization": _basic("user:pw")}, None)
    assert gen._auth({"auth_file": "nope"}) == ({}, f"no credential at {d / 'nope'}")
    assert salad.read_key("salad-key") == "k"
    with pytest.raises(RuntimeError, match=str(d / "nope")):
        salad.read_key("nope")


def test_example_config_shows_no_inline_credential():
    import re
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / "config.example.toml").read_text()
    settings = [line for line in text.splitlines() if re.match(r"#[^ #\n]", line)]
    assert not [line for line in settings if re.match(r"#api_auth\s*=", line)]
    assert not [line for line in settings
                if re.search(r"password|secret|token", line.split("=", 1)[-1], re.I)]
    assert any(line.startswith("#api_auth_file") for line in settings)
