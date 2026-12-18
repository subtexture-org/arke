"""Auth mode and the route gate: what each class of route answers in each mode."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from arke import subtexture_auth as st
from authkit import (ADMIN, DAY, ME, OTHER, header, key, legacy_claims, make_grant,
                     make_service_token, sign, x_of)

SOUL = st.SOUL_IRI


@pytest.fixture
def identity(monkeypatch):
    """An identity directory with three keys (ME seed 1, OTHER seed 2, ADMIN seed 3),
    ADMIN as the machine owner, and one grant to a service. Returns helpers."""
    cfg = st.SubtexturePaths.from_env().subtexture_config_dir()
    ident = cfg / "identity"
    ident.mkdir(parents=True)
    (ident / "jwks.json").write_text(json.dumps({"keys": [
        {"kty": "OKP", "crv": "Ed25519", "kid": ME, "x": x_of(1)},
        {"kty": "OKP", "crv": "Ed25519", "kid": OTHER, "x": x_of(2)},
        {"kty": "OKP", "crv": "Ed25519", "kid": ADMIN, "x": x_of(3)}]}))
    (ident / "owner.json").write_text(json.dumps(
        {"owner": f"{SOUL}{ADMIN}", "genesis": ADMIN, "since": 1}))
    now = int(time.time())
    grants = []

    def plain(kid=ME, seed=1, iat=None, exp=None):
        return "Bearer " + sign(key(seed), header(kid),
                                legacy_claims(kid, iat or now - 5, exp or now + 600))

    def service(scope, kid=ME, seed=1, name="render-ui", jti=None):
        jti = jti or f"g{len(grants) + 1}"
        who = f"{SOUL}{kid}"
        g = make_grant(key(seed), kid, who, 9, scope, now - DAY, now + 89 * DAY, service=name, jti=jti)
        grants.append({"jti": jti, "grantor": kid, "service": name, "scope": scope, "x": x_of(9)})
        (ident / "grants.json").write_text(json.dumps({"grants": grants}))
        return "Bearer " + make_service_token(key(9), who, name, g, now - 5, now + 600)

    class Kit:
        pass

    kit = Kit()
    kit.dir, kit.config_dir, kit.plain, kit.service, kit.now = ident, cfg, plain, service, now
    return kit


@pytest.fixture
def client(monkeypatch):
    from arke import config, relay, server
    monkeypatch.setattr(config, "_cache", {
        "render_servers": {"box-a": "http://192.0.2.10:7860", "box-b": "http://192.0.2.11:7860"},
        "active": "box-a", "gen": {"kinds": {}}})
    monkeypatch.setattr(relay, "_backend_locks", {})
    # The render itself is not under test: every forwarded call answers 200 at once.
    monkeypatch.setattr(relay, "relay", lambda path, **kw: (200, b'{"ok": true}', "application/json"))
    with TestClient(server.app) as c:
        yield c


def _enforce(monkeypatch):
    monkeypatch.setenv("SUBTEXTURE_AUTH_MODE", "enforced")


USE_ROUTES = [("POST", "/forge-neo/sdapi/v1/txt2img"), ("GET", "/forge-neo/sdapi/v1/options"),
              ("GET", "/gen"), ("GET", "/gen/video"), ("POST", "/gen/video/pick/prompt"),
              ("GET", "/gen/video/on/s1/history"), ("GET", "/servers")]
OPEN_ROUTES = ["/arke/health", "/health", "/arke/whoami", "/openapi.json"]


# ── the mode ─────────────────────────────────────────────────────────────────────

def test_mode_env_then_file_then_permissive(monkeypatch):
    cfg = st.SubtexturePaths.from_env().global_config_file()
    assert st.auth_mode() == "permissive"                          # no file
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("[ports]\narke = 7407\n")
    assert st.auth_mode() == "permissive"                          # file without the key
    cfg.write_text('# comment\nauth_mode = "enforced" # strict\n[ports]\nsyrinx = 7405\n')
    assert st.auth_mode() == "enforced"
    cfg.write_text("auth_mode = 'permissive'\n")
    assert st.auth_mode() == "permissive"
    cfg.write_text('[ports]\nauth_mode = "enforced"\n')            # not top level: not the setting
    assert st.auth_mode() == "permissive"
    for bad in ('auth_mode = "enforce"\n', "auth_mode = enforced\n", "auth_mode = true\n",
                'auth_mode = ""\n'):
        cfg.write_text(bad)
        with pytest.raises(st.AuthError):
            st.auth_mode()
    monkeypatch.setenv("SUBTEXTURE_AUTH_MODE", "permissive")       # the variable wins over the file
    assert st.auth_mode() == "permissive"
    monkeypatch.setenv("SUBTEXTURE_AUTH_MODE", "  enforced ")
    assert st.auth_mode() == "enforced"
    monkeypatch.setenv("SUBTEXTURE_AUTH_MODE", "strict")
    with pytest.raises(st.AuthError):
        st.auth_mode()
    monkeypatch.setenv("SUBTEXTURE_AUTH_MODE", " ")                # blank counts as unset
    with pytest.raises(st.AuthError):
        st.auth_mode()                                             # ...so the malformed file speaks


def test_gate_rereads_the_mode_after_two_seconds_and_fails_closed():
    cfg = st.SubtexturePaths.from_env().global_config_file()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    clock = [100.0]
    gate = st.Gate(ttl=2.0, clock=lambda: clock[0])
    assert gate.mode() == "permissive"
    cfg.write_text('auth_mode = "enforced"\n')
    clock[0] += 1.9
    assert gate.mode() == "permissive"                             # still the cached reading
    clock[0] += 0.2
    assert gate.mode() == "enforced"
    cfg.write_text('auth_mode = "enforcd"\n')
    clock[0] += 2.1
    assert gate.mode() == "enforced" and "unknown auth_mode" in gate.mode_error
    cfg.write_text('auth_mode = "permissive"\n')
    clock[0] += 2.1
    assert gate.mode() == "permissive" and gate.mode_error is None


def test_health_reports_the_mode_and_a_malformed_setting_reads_as_enforced(client, monkeypatch):
    from arke import server
    assert client.get("/arke/health").json()["authMode"] == "permissive"
    monkeypatch.setenv("SUBTEXTURE_AUTH_MODE", "enforced")
    monkeypatch.setattr(server, "gate", st.Gate())
    h = client.get("/arke/health").json()
    assert h["authMode"] == "enforced" and "authModeError" not in h
    monkeypatch.setenv("SUBTEXTURE_AUTH_MODE", "nonsense")
    monkeypatch.setattr(server, "gate", st.Gate())
    h = client.get("/health").json()
    assert h["authMode"] == "enforced" and "unknown auth_mode" in h["authModeError"]
    assert client.get("/servers").status_code == 401               # and it is enforced in fact


# ── permissive ───────────────────────────────────────────────────────────────────

def test_permissive_no_header_is_allowed_as_before(client, identity):
    assert client.post("/forge-neo/sdapi/v1/txt2img", content=b"{}").status_code == 200
    assert client.get("/servers").status_code == 200
    assert client.get("/gen").status_code == 200
    assert client.post("/servers/active", json={"name": "box-b"}).status_code == 200


@pytest.mark.parametrize("bad", ["Bearer not.a.jwt", "Bearer hello", "Basic dXNlcjpwdw==", "Bearer   ",
                                 "Token abc"])
def test_permissive_a_bad_authorization_header_is_401_on_every_gated_route(client, identity, bad):
    for method, path in USE_ROUTES + [("POST", "/servers/active")]:
        r = client.request(method, path, headers={"Authorization": bad}, content=b"{}")
        assert r.status_code == 401, (method, path)
        body = r.json()
        assert body["origin"] == "arke" and body["reason"] == "unauthorized"
        assert "was not accepted" in body["error"]
        assert r.headers["www-authenticate"].startswith('Bearer realm="subtexture", error="invalid_token"')
    for path in ("/arke/health", "/health", "/openapi.json"):
        assert client.get(path, headers={"Authorization": bad}).status_code == 200


def test_permissive_expired_and_wrongly_signed_tokens_are_401(client, identity):
    expired = identity.plain(iat=identity.now - 7200, exp=identity.now - 1)
    forged = "Bearer " + sign(key(2), header(ME), legacy_claims(ME, identity.now, identity.now + 60))
    unlisted = "Bearer " + sign(key(1), header("0" * 40), legacy_claims(ME, identity.now, identity.now + 60))
    for token, why in ((expired, "expired"), (forged, "signature does not match"),
                       (unlisted, "no squaddie")):
        r = client.get("/servers", headers={"Authorization": token})
        assert r.status_code == 401 and why in r.json()["error"]
        assert client.get("/arke/whoami", headers={"Authorization": token}).status_code == 401


def test_permissive_a_valid_token_is_allowed_and_scope_is_not_asked_for(client, identity):
    for token in (identity.plain(), identity.service("pan:read")):
        r = client.post("/forge-neo/sdapi/v1/txt2img", content=b"{}", headers={"Authorization": token})
        assert r.status_code == 200


def test_permissive_admin_route_refuses_a_token_that_is_not_the_owners(client, identity):
    def switch(token):
        return client.post("/servers/active", json={"name": "box-b"}, headers={"Authorization": token})

    r = switch(identity.plain())                                   # a valid identity, not the owner
    assert r.status_code == 403 and r.json()["reason"] == "forbidden"
    assert "restricted to the machine owner" in r.json()["error"]
    assert switch(identity.service("arke:use", kid=ADMIN, seed=3)).status_code == 403   # a service never
    assert switch(identity.plain(kid=ADMIN, seed=3)).status_code == 200


# ── enforced ─────────────────────────────────────────────────────────────────────

def test_enforced_open_routes_need_no_token(client, identity, monkeypatch):
    _enforce(monkeypatch)
    for path in OPEN_ROUTES:
        assert client.get(path).status_code == 200, path
    assert client.get("/arke/health").json()["authMode"] == "enforced"


def test_enforced_everything_else_is_401_without_a_token(client, identity, monkeypatch):
    _enforce(monkeypatch)
    for method, path in USE_ROUTES + [("POST", "/servers/active")]:
        r = client.request(method, path, content=b"{}")
        assert r.status_code == 401, (method, path)
        assert r.json()["origin"] == "arke" and r.json()["reason"] == "unauthorized"
        assert r.headers["www-authenticate"] == 'Bearer realm="subtexture"'
        bad = client.request(method, path, content=b"{}", headers={"Authorization": "Bearer x.y.z"})
        assert bad.status_code == 401, (method, path)
    assert client.post("/health").status_code in (401, 405)        # only GET is open


def test_enforced_an_identitys_own_token_may_use_every_route(client, identity, monkeypatch):
    _enforce(monkeypatch)
    token = {"Authorization": identity.plain(kid=OTHER, seed=2)}
    assert client.post("/forge-neo/sdapi/v1/txt2img", content=b"{}", headers=token).status_code == 200
    assert client.get("/forge-neo/sdapi/v1/options", headers=token).status_code == 200
    assert client.get("/servers", headers=token).status_code == 200
    assert client.get("/gen", headers=token).status_code == 200
    assert client.get("/gen/video", headers=token).status_code == 404   # past the gate: no such kind


def test_enforced_a_service_token_needs_the_arke_use_scope(client, identity, monkeypatch):
    _enforce(monkeypatch)
    without = {"Authorization": identity.service("pan:read syrinx:read")}
    for method, path in USE_ROUTES:
        r = client.request(method, path, content=b"{}", headers=without)
        assert r.status_code == 403, (method, path)
        body = r.json()
        assert body["reason"] == "forbidden" and body["scope_required"] == "arke:use"
        assert 'does not include the required scope "arke:use"' in body["error"]
        assert r.headers["www-authenticate"] == \
            'Bearer realm="subtexture", error="insufficient_scope", scope="arke:use"'
    with_scope = {"Authorization": identity.service("pan:read arke:use", name="render-worker")}
    assert client.post("/forge-neo/sdapi/v1/txt2img", content=b"{}", headers=with_scope).status_code == 200
    assert client.get("/servers", headers=with_scope).status_code == 200


def test_enforced_a_revoked_grant_stops_working_at_once(client, identity, monkeypatch):
    _enforce(monkeypatch)
    token = {"Authorization": identity.service("arke:use")}
    assert client.get("/servers", headers=token).status_code == 200
    doc = json.loads((identity.dir / "grants.json").read_text())
    doc["grants"][0]["ended"] = identity.now
    (identity.dir / "grants.json").write_text(json.dumps(doc))
    r = client.get("/servers", headers=token)
    assert r.status_code == 401 and "has been ended" in r.json()["error"]


def test_enforced_admin_route_needs_the_machine_owners_own_token(client, identity, monkeypatch):
    _enforce(monkeypatch)

    def switch(token=None):
        return client.post("/servers/active", json={"name": "box-b"},
                           headers={"Authorization": token} if token else {})

    assert switch().status_code == 401
    assert switch(identity.plain()).status_code == 403
    assert switch(identity.service("arke:use", kid=ADMIN, seed=3)).status_code == 403
    r = switch(identity.plain(kid=ADMIN, seed=3))
    assert r.status_code == 200 and r.json()["active"] == "box-b"
    (identity.dir / "owner.json").unlink()
    r = switch(identity.plain(kid=ADMIN, seed=3))
    assert r.status_code == 403 and "no machine owner is recorded" in r.json()["error"]


def test_enforced_with_no_key_list_refuses_instead_of_opening(client, monkeypatch):
    _enforce(monkeypatch)
    assert client.get("/servers").status_code == 401
    r = client.get("/servers", headers={"Authorization": "Bearer " + sign(
        key(1), header(ME), legacy_claims(ME, int(time.time()), int(time.time()) + 60))})
    assert r.status_code == 401 and "cannot read the list" in r.json()["error"]


# ── whoami ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", ["permissive", "enforced"])
def test_whoami(client, identity, monkeypatch, mode):
    monkeypatch.setenv("SUBTEXTURE_AUTH_MODE", mode)
    r = client.get("/arke/whoami")
    assert r.status_code == 200
    assert r.json() == {"identity": "subtexture", "caller": None, "actor": None,
                        "service": "arke", "authMode": mode}

    r = client.get("/arke/whoami", headers={"Authorization": identity.plain()})
    body = r.json()
    assert r.status_code == 200
    assert body["caller"] == f"{SOUL}{ME}" and body["actor"] is None
    assert body["genesis"] == ME and body["scope"] is None and body["expires"] == identity.now + 600

    r = client.get("/arke/whoami", headers={"Authorization": identity.service("arke:use pan:read")})
    body = r.json()
    assert (body["caller"], body["actor"], body["scope"]) == (f"{SOUL}{ME}", "render-ui",
                                                              ["arke:use", "pan:read"])

    for bad in ("Bearer subtexture-auth-verify-bogus-probe", "Bearer a.b.c", "Basic dXNlcjpwdw==",
                identity.plain(iat=identity.now - 7200, exp=identity.now - 1)):
        r = client.get("/arke/whoami", headers={"Authorization": bad})
        assert r.status_code == 401 and r.json()["reason"] == "unauthorized", bad


# ── details the reference pins down ──────────────────────────────────────────────

def test_strict_parsing_details():
    assert st._b64url("AQID") == b"\x01\x02\x03"
    for bad in ("AQID=", "AQ+D", "A", "AR"):                       # padding, wrong alphabet, bad
        with pytest.raises(ValueError):                            # length, stray trailing bits
            st._b64url(bad)
    with pytest.raises(ValueError):
        st._json(b'{"exp": NaN}')
    assert st._u64({"exp": 1.0}, "exp") is None and st._u64({"exp": True}, "exp") is None
    assert st._u64({"exp": -1}, "exp") is None and st._u64({"exp": 7}, "exp") == 7
    assert st._u64([1], "exp") is None


def test_a_small_order_key_never_verifies():
    identity_point = bytes([1] + [0] * 31)
    assert st._small_order(st._decompress(identity_point))
    assert not st._verify_strict(identity_point, b"anything", bytes(64))
    with pytest.raises(st.AuthError):
        st._usable_key(bytes([2] + [0] * 31), "the key")           # not on the curve


def test_the_module_has_no_arke_imports():
    import ast
    from pathlib import Path
    tree = ast.parse(Path(st.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("arke"), ast.dump(node)
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("arke") for a in node.names)
