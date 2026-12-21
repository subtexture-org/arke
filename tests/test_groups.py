"""Rented groups: what the control reports from the provider's answer, what a change
asks the provider for, and what it costs."""
import pytest

from arke import config, controls, groups, salad

CFG = {"render_servers": {}, "gen": {"kinds": {}},
       "rented_groups": {"org": "o", "project": "p", "api_key_file": "k",
                         "groups": {"pics": {"label": "Rented pictures", "capability": "pictures"},
                                    "clips": {}}}}


def _group(name, status, running=0, allocating=0, stopping=0, replicas=2, priority="low"):
    return {"name": name, "replicas": replicas, "priority": priority, "update_time": "t1",
            "container": {"resources": {"gpu_classes": ["a", "b"]}},
            "current_state": {"status": status, "instance_status_counts": {
                "running_count": running, "allocating_count": allocating,
                "creating_count": 0, "stopping_count": stopping}}}


@pytest.fixture
def provider(monkeypatch):
    class Provider:
        groups: dict = {}
        posts: list = []

    p = Provider()
    p.groups = {"pics": _group("pics", "stopped"), "clips": _group("clips", "stopped", replicas=1),
                "not-listed": _group("not-listed", "running", running=2)}
    p.posts = []

    def post(org, path, key):
        p.posts.append(path)
        name, verb = path.split("/")[-2:]
        p.groups[name]["current_state"]["status"] = "running" if verb == "start" else "stopped"
        if verb == "start":
            p.groups[name]["current_state"]["instance_status_counts"]["allocating_count"] = 1

    monkeypatch.setattr(config, "_cache", CFG)
    monkeypatch.setattr(salad, "read_key", lambda path: "key")
    monkeypatch.setattr(salad, "groups", lambda org, project, key: list(p.groups.values()))
    monkeypatch.setattr(salad, "gpu_classes", lambda org, key: [
        {"id": "a", "prices": [{"priority": "low", "price": "0.10"}, {"priority": "high", "price": "0.50"}]},
        {"id": "b", "prices": [{"priority": "low", "price": "0.20"}]}])
    monkeypatch.setattr(salad, "post", post)
    monkeypatch.setattr(groups, "_rows", {})
    monkeypatch.setattr(groups, "_prices", {})
    monkeypatch.setattr(groups, "_error", None)
    groups.refresh()
    return p


def _entry(name="pics"):
    return next(e for e in controls.entries(True, None) if e["id"] == f"group.{name}.run")


def test_a_stopped_group_shows_its_price_and_what_starting_rents(provider):
    e = _entry()
    assert e["kind"] == "toggle" and e["value"] is False and e["state"] == "ready"
    assert e["label"] == "Rented pictures" and e["capability"] == "pictures" and e["group"] == "rented"
    assert e["costs"] == {"amount": 0.3, "currency": "USD", "per": "hour"}     # mean 0.15 x 2
    assert "2 machines" in e["confirm"] and "$0.30 an hour" in e["confirm"]
    assert [x["id"] for x in controls.entries(True, None)] == [
        "render.active", "group.clips.run", "group.pics.run"]                 # only the listed


def test_starting_asks_the_provider_and_reports_the_wait_for_machines(provider):
    e = controls.change("group.pics.run", {"value": True})
    assert provider.posts == ["projects/p/containers/pics/start"]
    assert e["state"] == "changing" and e["value"] is False and e["target"] is True
    assert "0 of 2 up, 1 being found" in e["detail"] and e["retryAfterMs"] == 30000
    provider.groups["pics"] = _group("pics", "running", running=2)
    groups.refresh()
    e = _entry()
    assert e["state"] == "ready" and e["value"] is True and "2 of 2 up" in e["detail"]
    assert "requests they serve will fail" in e["confirm"]


def test_stopping_asks_the_provider_and_shows_machines_still_up(provider):
    provider.groups["pics"] = _group("pics", "running", running=2)
    groups.refresh()
    provider.groups["pics"]["current_state"]["instance_status_counts"]["stopping_count"] = 0
    e = controls.change("group.pics.run", {"value": False})
    assert provider.posts == ["projects/p/containers/pics/stop"]
    assert e["state"] == "changing" and e["target"] is False and "2 of 2 still up" in e["detail"]


def test_a_group_asked_to_run_with_no_machine_stays_changing(provider):
    provider.groups["clips"] = _group("clips", "running", allocating=1, replicas=1)
    groups.refresh()
    e = _entry("clips")
    assert e["state"] == "changing" and e["value"] is False and e["target"] is True
    assert "gives up the wait" in e["confirm"] and e["costs"]["amount"] == 0.15


@pytest.mark.parametrize("body,status,error", [({"value": "on"}, 422, "bad_value"),
                                                ({}, 422, "bad_value"),
                                                ({"reset": True}, 422, "no_default")])
def test_a_refused_change_asks_the_provider_for_nothing(provider, body, status, error):
    with pytest.raises(controls.Refused) as r:
        controls.change("group.pics.run", body)
    assert (r.value.status, r.value.error) == (status, error) and provider.posts == []


def test_a_group_that_is_not_listed_has_no_control(provider):
    with pytest.raises(controls.Refused) as r:
        controls.change("group.not-listed.run", {"value": False})
    assert r.value.status == 404 and provider.posts == []


def test_a_provider_that_cannot_be_read_makes_the_control_unavailable(provider, monkeypatch):
    def down(org, project, key):
        raise OSError("no route")
    monkeypatch.setattr(salad, "groups", down)
    groups.refresh()
    e = _entry()
    assert e["state"] == "unavailable" and "could not be read" in e["detail"] and e["value"] is None
    with pytest.raises(controls.Refused) as r:
        controls.change("group.pics.run", {"value": True})
    assert r.value.status == 409 and provider.posts == []


def test_a_refusal_from_the_provider_is_passed_on(provider, monkeypatch):
    def refuse(org, path, key):
        raise OSError("HTTP 403")
    monkeypatch.setattr(salad, "post", refuse)
    with pytest.raises(controls.Refused) as r:
        controls.change("group.pics.run", {"value": True})
    assert r.value.status == 502 and r.value.error == "provider_refused"


def test_no_thread_and_no_read_without_listed_groups(monkeypatch):
    monkeypatch.setattr(config, "_cache", {"render_servers": {}, "gen": {"kinds": {}}})
    monkeypatch.setattr(groups, "_thread", None)
    monkeypatch.setattr(salad, "groups", lambda *a: pytest.fail("the provider was read"))
    groups.start()
    groups.refresh()
    assert groups._thread is None
