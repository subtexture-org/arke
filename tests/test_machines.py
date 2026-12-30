"""A machine that runs one server at a time: what its control reports, and what a
change stops, starts and waits for."""
import threading

import pytest
from fastapi.testclient import TestClient

from arke import config, controls, gen, machines, relay

PICS, CLIPS = "http://192.0.2.10:7860/p", "http://192.0.2.10:8188/queue"
CAP, EMB = "http://192.0.2.10:8000/healthz", "http://192.0.2.10:8010/healthz"
CFG = {
    "render_servers": {"box": "http://192.0.2.10:7860"}, "active": "box",
    "machines": {"box": {
        "label": "GPU box", "ssh": ["ssh", "box"], "wait_idle_s": 0, "start_timeout_s": 0,
        "uses": {
            "pictures": {"label": "Pictures", "start": "start-pics", "stop": "stop-pics",
                         "probe": PICS, "render_server": "box"},
            "clips": {"label": "Clips", "start": "start-clips", "stop": "stop-clips",
                      "probe": CLIPS,
                      "queue_fields": {"running": "queue_running", "pending": "queue_pending"}},
            "mine": {"label": "Clips, mine", "as": "clips", "pooled": False}}}},
    "gen": {"kinds": {"ltx": {"probe_path": "/queue", "servers": {
        "box": {"url": "http://192.0.2.10:8188", "when": {"machine": "box", "use": "clips"}}}}}},
}


@pytest.fixture
def box(monkeypatch):
    """The machine as a set of servers that answer, and the commands run on it."""
    class Box:
        up: set = set()
        ran: list = []
        queue: int = 0
        dead: set = set()                 # start commands that do nothing

    b = Box()
    b.up, b.ran, b.dead = set(), [], set()
    names = {PICS: "pictures", CLIPS: "clips", CAP: "cap", EMB: "emb"}
    commands = {"start-pics": ("add", "pictures"), "stop-pics": ("discard", "pictures"),
                "start-clips": ("add", "clips"), "stop-clips": ("discard", "clips"),
                "start-import": ("update", {"cap", "emb"}),
                "stop-import": ("difference_update", {"cap", "emb"})}

    def get(url):
        up = names[url] in b.up
        return {"up": up, "doc": {"queue_running": [1] * b.queue, "queue_pending": []} if up else None}

    def ssh(machine, command):
        b.ran.append(command)
        if command not in b.dead:
            op, name = commands[command]
            getattr(b.up, op)(name)

    monkeypatch.setattr(config, "_cache", CFG)
    monkeypatch.setattr(machines, "_get", get)
    monkeypatch.setattr(machines, "_ssh", ssh)
    monkeypatch.setattr(machines, "_spawn", machines._run)       # a change runs to its end
    monkeypatch.setattr(machines, "_POLL_S", 0)
    monkeypatch.setattr(machines, "_seen", {})
    monkeypatch.setattr(machines, "_changing", {})
    monkeypatch.setattr(machines, "_failed", {})
    monkeypatch.setattr(relay, "_backend_locks", {})
    monkeypatch.setattr(gen, "refresh", lambda: None)
    return b


def _with_import(monkeypatch):
    cfg = {**CFG, "machines": {"box": {**CFG["machines"]["box"], "uses": {
        **CFG["machines"]["box"]["uses"],
        "import": {"label": "Import", "start": "start-import", "stop": "stop-import",
                   "probe": [CAP, EMB]}}}}}
    monkeypatch.setattr(config, "_cache", cfg)


def _entry():
    return next(e for e in controls.entries(True, None) if e["id"] == "machine.box.use")


def _set(value):
    return controls.change("machine.box.use", {"value": value})


def test_the_control_reports_what_answers_on_the_machine(box):
    e = _entry()
    assert e["kind"] == "select" and e["value"] == "off" and e["state"] == "ready"
    assert [o["value"] for o in e["options"]] == ["pictures", "clips", "mine", "off"]
    assert e["source"] == "default" and all("confirm" not in o for o in e["options"])
    box.up.add("clips")                    # started by hand: not offered to anyone
    machines._seen.clear()
    assert _entry()["value"] == "mine" and not machines.in_use("box", "clips")


def test_a_change_stops_what_runs_and_starts_what_was_chosen(box):
    assert _set("pictures")["value"] == "pictures" and box.ran == ["start-pics"]
    e = _set("clips")
    assert box.ran == ["start-pics", "stop-pics", "start-clips"] and box.up == {"clips"}
    assert e["value"] == "clips" and e["state"] == "ready" and e["source"] == "control"
    assert e["changedAt"] and machines.in_use("box", "clips")
    assert _set("off")["value"] == "off" and box.up == set() and box.ran[-1] == "stop-clips"


def test_the_same_server_under_another_use_is_neither_stopped_nor_started(box):
    _set("clips")
    assert machines.in_use("box", "clips")
    e = _set("mine")
    assert box.ran == ["start-clips"] and e["value"] == "mine"
    assert not machines.in_use("box", "clips")          # out of the pool, still running
    by = {o["value"]: o for o in e["options"]}
    assert "confirm" not in by["clips"] and "confirm" in by["pictures"] and "confirm" in by["off"]


def test_a_generation_server_is_listed_only_while_its_machine_is_on_that_use(box):
    kind = CFG["gen"]["kinds"]["ltx"]
    assert gen._expand(kind, None) == {}
    _set("clips")
    assert list(gen._expand(kind, None)) == ["box"]
    _set("mine")
    assert gen._expand(kind, None) == {}


def test_a_job_in_hand_is_waited_for_and_nothing_is_stopped_when_it_does_not_end(box):
    _set("clips")
    box.queue = 2
    e = _set("pictures")
    assert e["state"] == "failed" and "2 job(s)" in e["detail"] and "nothing was stopped" in e["detail"]
    assert box.up == {"clips"} and box.ran == ["start-clips"] and e["value"] == "clips"
    box.queue = 0
    assert _set("pictures")["state"] == "ready" and box.up == {"pictures"}


def test_a_render_in_hand_holds_the_change_and_new_renders_wait_behind_it(box):
    _set("pictures")
    lock = relay._lock_for("box")
    lock.acquire()                                      # a render is running
    e = _set("clips")
    assert e["state"] == "failed" and "still rendering" in e["detail"] and box.up == {"pictures"}
    lock.release()
    assert _set("clips")["state"] == "ready" and not lock.locked()


def test_a_server_that_does_not_come_up_is_reported_and_the_choice_is_not_stored(box):
    box.dead.add("start-pics")
    e = _set("pictures")
    assert e["state"] == "failed" and "did not answer" in e["detail"] and e["value"] == "off"
    assert machines.stored("box") == (None, None)
    box.dead.clear()
    assert _set("pictures")["state"] == "ready"


def test_a_machine_that_was_restarted_shows_as_it_is_and_choosing_again_starts_it(box):
    _set("pictures")
    box.up.clear()                                      # the machine rebooted
    machines._seen.clear()
    e = _entry()
    assert e["value"] == "off" and e["state"] == "failed" and "nothing answers" in e["detail"]
    assert _set("pictures")["state"] == "ready" and box.ran == ["start-pics", "start-pics"]


def test_while_a_change_runs_the_entry_says_so_and_a_second_change_is_refused(box, monkeypatch):
    monkeypatch.setattr(machines, "_spawn", lambda m, t: None)   # the change never ends
    e = _set("pictures")
    assert e["state"] == "changing" and e["target"] == "pictures" and e["retryAfterMs"] == 3000
    with pytest.raises(controls.Refused) as r:
        _set("clips")
    assert r.value.status == 409 and r.value.error == "busy"
    with pytest.raises(controls.Refused) as r:
        controls.change("machine.box.use", {"reset": True})
    assert r.value.error == "busy"


def test_reset_forgets_the_choice_and_runs_nothing(box):
    _set("clips")
    e = controls.change("machine.box.use", {"reset": True})
    assert box.ran == ["start-clips"] and e["source"] == "default" and e["value"] == "mine"


@pytest.mark.parametrize("body,error", [({"value": "rm -rf"}, "unknown_option"),
                                         ({"value": 3}, "bad_value"), ({}, "bad_value")])
def test_only_a_configured_use_is_taken_and_no_command_runs_otherwise(box, body, error):
    with pytest.raises(controls.Refused) as r:
        controls.change("machine.box.use", body)
    assert r.value.status == 422 and r.value.error == error and box.ran == []


def test_a_machine_with_no_way_to_reach_it_is_unavailable(box, monkeypatch):
    broken = {**CFG, "machines": {"box": {**CFG["machines"]["box"], "ssh": None}}}
    monkeypatch.setattr(config, "_cache", broken)
    e = _entry()
    assert e["state"] == "unavailable" and "ssh is not set" in e["detail"] and e["value"] is None
    with pytest.raises(controls.Refused) as r:
        _set("pictures")
    assert r.value.status == 409 and box.ran == []


def test_the_command_is_one_argument_after_the_configured_ssh(monkeypatch):
    import subprocess
    monkeypatch.setattr(config, "_cache", CFG)
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append((argv, kw.get("shell"))))
    machines._ssh("box", "cd ~/x && ./start.sh; true")
    assert seen == [(["ssh", "box", "cd ~/x && ./start.sh; true"], None)]


def test_over_http_a_change_answers_202_while_it_runs(box, monkeypatch):
    from arke import server, telemetry
    monkeypatch.setattr(machines, "_spawn", lambda m, t: None)
    with TestClient(server.app) as c:
        ids = [e["id"] for e in c.get("/arke/controls").json()["controls"]]
        assert ids == ["machine.box.use", "render.active", "server.box.pool"]
        r = c.post("/arke/controls/machine.box.use", json={"value": "clips"})
        assert r.status_code == 202 and r.json()["target"] == "clips"


def test_a_use_with_several_probes_is_started_until_all_answer_and_stopped_while_any_does(
        box, monkeypatch):
    _with_import(monkeypatch)
    box.up.add("cap")                      # half of it left running by hand
    machines._seen.clear()
    assert _entry()["value"] == "import"
    e = _set("import")                     # its start runs again for the missing half
    assert box.ran == ["start-import"] and box.up == {"cap", "emb"} and e["value"] == "import"
    box.up.discard("emb")                  # one half has died: a switch away still stops it
    machines._seen.clear()
    e = _set("pictures")
    assert box.ran[1:] == ["stop-import", "start-pics"] and box.up == {"pictures"}
    assert _set("import")["value"] == "import" and box.up == {"cap", "emb"}


def test_a_use_with_several_probes_names_the_one_that_did_not_answer(box, monkeypatch):
    _with_import(monkeypatch)
    monkeypatch.setattr(machines, "_ssh",          # its start brings up only one half
                        lambda machine, command: box.ran.append(command) or box.up.add("cap"))
    _set("import")
    assert EMB in machines.failed("box") and CAP not in machines.failed("box")


def test_a_not_pooled_picture_use_keeps_the_server_out_of_the_render_pool(box, monkeypatch):
    cfg = {**CFG, "machines": {"box": {**CFG["machines"]["box"], "uses": {
        **CFG["machines"]["box"]["uses"],
        "pictures-mine": {"label": "Pictures, mine", "as": "pictures", "pooled": False}}}}}
    monkeypatch.setattr(config, "_cache", cfg)
    assert _set("pictures")["value"] == "pictures" and relay.pool_names() == ["box"]
    e = _set("pictures-mine")                      # same server: nothing stopped or started
    assert box.ran == ["start-pics"] and box.up == {"pictures"} and e["value"] == "pictures-mine"
    assert relay.pool_names() == [] and machines.withheld("box")
    assert _set("pictures")["value"] == "pictures" and relay.pool_names() == ["box"]
