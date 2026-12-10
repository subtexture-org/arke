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
