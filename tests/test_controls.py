"""The controls list and a change to one control, with who may make it."""
import json

import pytest

from test_auth import ADMIN, _enforce, client, identity  # noqa: F401  (fixtures)


def _active(c, **kw):
    doc = c.get("/arke/controls", **kw).json()
    assert doc["service"] == "arke"
    return next(e for e in doc["controls"] if e["id"] == "render.active")


FIELDS = {"id", "capability", "group", "order", "label", "help", "kind", "value", "target",
          "options", "state", "detail", "retryAfterMs", "canChange", "cannotChangeReason",
          "costs", "confirm", "needsRestart", "source", "changedAt", "version"}


def test_the_list_has_every_field_and_the_configured_server(client, identity):
    e = _active(client)
    assert set(e) == FIELDS
    assert e["kind"] == "select" and e["value"] == "box-a" and e["source"] == "own file"
    assert [o["value"] for o in e["options"]] == ["box-a", "box-b"]
    assert e["state"] == "ready" and e["canChange"] is True and e["costs"] is None


def test_a_change_answers_the_updated_entry_and_a_reset_undoes_it(client, identity):
    before = _active(client)
    r = client.post("/arke/controls/render.active",
                    json={"value": "box-b", "version": before["version"]})
    after = r.json()
    assert r.status_code == 200 and after["value"] == "box-b" and after["source"] == "control"
    assert after["changedAt"] and after["version"] != before["version"]
    assert client.get("/servers").json()["active"] == "box-b"
    back = client.post("/arke/controls/render.active", json={"reset": True}).json()
    assert back["value"] == "box-a" and back["source"] == "own file" and back["changedAt"] is None


def test_a_stale_version_is_refused_with_409(client, identity):
    old = _active(client)["version"]
    client.post("/arke/controls/render.active", json={"value": "box-b"})
    r = client.post("/arke/controls/render.active", json={"value": "box-a", "version": old})
    assert r.status_code == 409 and r.json()["error"] == "stale_version" and r.json()["detail"]
    assert _active(client)["value"] == "box-b"


@pytest.mark.parametrize("path,body,status,error", [
    ("/arke/controls/nope", {"value": "x"}, 404, "unknown_control"),
    ("/arke/controls/render.active", {"value": "box-z"}, 422, "unknown_option"),
    ("/arke/controls/render.active", {}, 422, "bad_value"),
    ("/arke/controls/render.active", [1], 422, "bad_body"),
])
def test_a_refused_change_says_why(client, identity, path, body, status, error):
    r = client.post(path, content=json.dumps(body))
    assert r.status_code == status and r.json()["error"] == error and r.json()["detail"]


def test_enforced_only_the_owner_or_a_service_the_owner_gave_admin_may_change(
        client, identity, monkeypatch):
    _enforce(monkeypatch)

    def change(token=None):
        return client.post("/arke/controls/render.active", json={"value": "box-b"},
                           headers={"Authorization": token} if token else {})

    def can(token):
        return _active(client, headers={"Authorization": token})

    assert change().status_code == 401
    assert change(identity.plain()).status_code == 403                       # not the owner
    user = identity.service("arke:use", kid=ADMIN, seed=3)
    assert change(user).status_code == 403                                   # no admin scope
    assert can(user)["canChange"] is False and "arke:admin" in can(user)["cannotChangeReason"]
    stranger = identity.service("arke:use arke:admin", name="other-ui")      # granted by a non-owner
    r = change(stranger)
    assert r.status_code == 403 and "machine owner" in r.json()["error"]
    admin = identity.service("arke:use arke:admin", kid=ADMIN, seed=3, name="owner-ui")
    assert can(admin)["canChange"] is True
    assert change(admin).status_code == 200
    assert change(identity.plain(kid=ADMIN, seed=3)).status_code == 200      # the owner's own token


def test_the_command_line_lists_and_sets(client, identity, monkeypatch, capsys):
    from arke import daemon

    def call(method, route, body, token):
        r = client.request(method, route, content=json.dumps(body) if body is not None else None)
        return r.status_code, r.json()

    monkeypatch.setattr(daemon, "_call", call)
    assert daemon.controls() == 0
    out = capsys.readouterr().out
    assert "render.active" in out and "box-a" in out and "choices: box-a, box-b" in out
    assert daemon.set_control("render.active", "box-b") == 0
    assert "box-b" in capsys.readouterr().out
    assert daemon.set_control("render.active", "box-z") == 1
    assert "not a configured render server" in capsys.readouterr().err
    assert daemon.set_control("render.active", None, reset=True) == 0


def test_enforced_reading_the_list_needs_only_a_read_scope(client, identity, monkeypatch):
    _enforce(monkeypatch)

    def read(scope, name):
        return client.get("/arke/controls",
                          headers={"Authorization": identity.service(scope, name=name)})

    assert client.get("/arke/controls").status_code == 401
    r = read("pan:read", "a")
    assert r.status_code == 403 and r.json()["scope_required"] == "arke:read"
    for i, scope in enumerate(["arke:read", "arke:use", "arke:admin"]):
        r = read(scope, f"s{i}")
        assert r.status_code == 200 and r.json()["controls"][0]["canChange"] is False
    assert client.get("/servers", headers={"Authorization": identity.service("arke:read", name="z")}
                      ).status_code == 403                      # read opens nothing else


def test_with_no_token_given_the_command_asks_git_lex(monkeypatch):
    import subprocess

    from arke import daemon
    asked = []

    def run(cmd, **kw):
        asked.append(cmd[4:])
        owner = "--owner" in cmd
        return subprocess.CompletedProcess(cmd, 1 if owner else 0, "" if owner else "session-token\n", "")
    monkeypatch.setattr(subprocess, "run", run)
    assert daemon._own_token(change=False) == "session-token" and asked == [["--owner"], []]
    asked.clear()
    assert daemon._own_token(change=True) is None and asked == [["--owner"]]  # never the session's
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "owner-token\n", ""))
    assert daemon._own_token(change=True) == "owner-token"

    def missing(cmd, **kw):
        raise FileNotFoundError("git")
    monkeypatch.setattr(subprocess, "run", missing)
    assert daemon._own_token(change=False) is None
