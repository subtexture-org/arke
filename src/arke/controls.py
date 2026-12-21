"""arke.controls — the things a person can switch, as one list.

Every Subtexture service lists its controls the same way, so a page or a command
line can show and change them without knowing the service:

    GET  /arke/controls          {"service": "arke", "controls": [entry, ...]}
    POST /arke/controls/{id}     {"value": ..., "version": "..."}  or  {"reset": true}

An entry:

    id                  stable name, e.g. "render.active"
    capability, group   which row and which section of a page it belongs to
    order               stable position in the list
    label, help         fixed text
    kind                "toggle", "select" or "action" (an action has actionLabel)
    value               what is in effect
    target              the value being moved to while state is "changing", else null
    options             for a select: [{value, label, disabled?, reason?, costs?, confirm?}]
    state, detail       "ready", "changing", "failed" or "unavailable", and why
    retryAfterMs        while changing: when to read again
    canChange           whether this caller may change it; cannotChangeReason when not
    costs               {amount, currency, per} for something rented, else null
    confirm             a sentence to show before a disruptive change, else null
    needsRestart        whether a change waits for a restart
    source              "default", "stack file", "own file" or "control"
    changedAt           when a control last set it, else null
    version             send it back with a change; a stale one is refused with 409

A change answers with the updated entry. A refused change answers
{"error": "<code>", "detail": "<plain words>"}.
"""
from __future__ import annotations

import hashlib
import json

from . import groups, machines, relay


class Refused(Exception):
    """A change that was not made. `status` is the HTTP status, `error` a short code,
    `detail` plain words."""

    def __init__(self, status: int, error: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.error, self.detail = status, error, detail

    def body(self) -> dict:
        return {"error": self.error, "detail": self.detail}


def _version(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _entry(**fields) -> dict:
    base = {"target": None, "options": None, "retryAfterMs": None, "costs": None,
            "confirm": None, "needsRestart": False, "changedAt": None}
    return base | fields


# ── render.active ────────────────────────────────────────────────────────────────

def _render_active() -> dict:
    servers = relay.servers()
    value = relay.active_name()
    source, changed_at = relay.active_source()
    if not servers:
        state, detail = "unavailable", "no render server is configured"
    elif value not in servers:
        state, detail = "failed", "no active render server is chosen"
    else:
        state, detail = "ready", f"requests that need one server go to {servers[value]}"
    return _entry(
        id="render.active", capability="pictures", group="backends", order=10,
        label="Active render server",
        help="The render server that takes every request that is not spread across "
             "the pool, such as upscales and model listings.",
        kind="select", value=value or None,
        options=[{"value": name, "label": name} for name in sorted(servers)],
        state=state, detail=detail, source=source, changedAt=changed_at,
        version=_version("render.active", value, source, changed_at))


def _set_render_active(body: dict) -> None:
    if body.get("reset") is True:
        relay.reset_active()
        return
    name = body.get("value")
    if not isinstance(name, str) or not name:
        raise Refused(422, "bad_value", 'send {"value": "<server name>"} or {"reset": true}')
    try:
        relay.switch(name)
    except KeyError:
        raise Refused(422, "unknown_option",
                      f"{name!r} is not a configured render server; the choices are "
                      f"{sorted(relay.servers())}") from None


# ── server.<name>.pool ───────────────────────────────────────────────────────────

def _server_pool(name: str) -> dict:
    pool = relay.pool_names()
    value = name in pool
    chosen = name in relay.pool_choices()
    changed_at = relay.pool_choice_set_at(name) if chosen else None
    source = "control" if chosen else ("own file" if relay.in_config_pool(name) else "default")
    if value:
        detail = f"takes picture jobs with {len(pool) - 1} other server(s)" if len(pool) > 1 \
            else "the only server taking picture jobs"
    else:
        detail = "takes no picture jobs from the pool"
    confirm = None
    if value and pool == [name]:
        confirm = (f"{name} is the only server in the pool. With it out, picture requests "
                   "are refused until a server is put back.")
    return _entry(
        id=f"server.{name}.pool", capability="pictures", group="backends", order=15,
        label=f"{name} in the pool",
        help="Whether picture jobs may be sent to this render server. Out of the pool it "
             "is still reachable, and still serves as the active server if it is chosen.",
        kind="toggle", value=value, state="ready", detail=detail, confirm=confirm,
        source=source, changedAt=changed_at,
        version=_version("server.pool", name, value, source, changed_at))


def _set_server_pool(name: str, body: dict) -> None:
    if body.get("reset") is True:
        relay.set_pool_choice(name, None)
        return
    value = body.get("value")
    if not isinstance(value, bool):
        raise Refused(422, "bad_value", 'send {"value": true}, {"value": false} or {"reset": true}')
    relay.set_pool_choice(name, value)


# ── machine.<name>.use ───────────────────────────────────────────────────────────

def _machine_use(name: str) -> dict:
    cfg = machines.spec()[name]
    what = str(cfg.get("label") or name)
    wrong = machines.problem(name)
    chosen, set_at = machines.stored(name)
    value = machines.current(name) if not wrong else None
    moving, failed = machines.changing(name), machines.failed(name)
    target = retry = None
    if wrong:
        state, detail = "unavailable", wrong
    elif moving:
        state, detail, target, retry = "changing", moving["step"], moving["target"], 3000
    elif failed:
        state, detail = "failed", failed
    elif chosen is not None and chosen != value:
        state = "failed"
        detail = (f"set to {machines.label(name, chosen)}, but "
                  + ("nothing answers on it" if value == machines.OFF
                     else f"it is on {machines.label(name, value)}")
                  + "; choose again to change it")
    else:
        state = "ready"
        detail = ("nothing is running on it" if value == machines.OFF
                  else f"{machines.label(name, value)} is answering")
    stops = None
    if not wrong and value != machines.OFF:
        stops = (f"This stops {machines.label(name, value)} on {what}, after its work in "
                 "hand. Requests that need it will fail until it is chosen again.")
    options = []
    for use in [*machines.uses(name), machines.OFF]:
        same = (not wrong and value != machines.OFF and use != machines.OFF
                and machines._server(name, use) == machines._server(name, value))
        options.append({"value": use, "label": machines.label(name, use)}
                       | ({"confirm": stops} if stops and use != value and not same else {}))
    return _entry(
        id=f"machine.{name}.use", capability="machines", group="backends",
        order=5, label=what,
        help="Which server this machine runs. It can run one at a time; Arke waits for "
             "the work in hand, stops it, and starts the one chosen.",
        kind="select", value=value, target=target, retryAfterMs=retry, options=options,
        state=state, detail=detail,
        source="control" if chosen is not None else "default", changedAt=set_at,
        version=_version("machine", name, value, target, state, chosen, set_at, detail))


def _set_machine_use(name: str, body: dict) -> None:
    wrong = machines.problem(name)
    if wrong:
        raise Refused(409, "unavailable", wrong)
    if body.get("reset") is True:
        if machines.changing(name):
            raise Refused(409, "busy", "a change is under way; read the control again when it is done")
        machines.forget(name)
        return
    use = body.get("value")
    choices = [*machines.uses(name), machines.OFF]
    if not isinstance(use, str) or not use:
        raise Refused(422, "bad_value", 'send {"value": "<use>"} or {"reset": true}')
    if use not in choices:
        raise Refused(422, "unknown_option",
                      f"{use!r} is not a use of this machine; the choices are {choices}")
    if not machines.change(name, use):
        raise Refused(409, "busy", "a change is under way; read the control again when it is done")


# ── group.<name>.run ─────────────────────────────────────────────────────────────

def _group_run(name: str) -> dict:
    cfg = groups.names()[name]
    what = str(cfg.get("label") or name)
    wrong, row = groups.problem(), groups.row(name)
    value = target = retry = costs = confirm = None
    if wrong:
        state, detail = "unavailable", wrong
    elif row is None:
        state, detail = "unavailable", "the provider lists no group of this name in the project"
    else:
        n, up = row["replicas"], row["running"]
        machines_ = f"{n} machine" + ("" if n == 1 else "s")
        if row["price"] is not None:
            costs = {"amount": row["price"], "currency": "USD", "per": "hour"}
        asked_on = row["status"] != "stopped"
        retry = int(float(groups.spec().get("refresh_seconds") or 30) * 1000)
        if not asked_on and not (up or row["stopping"]):
            value, state, retry = False, "ready", None
            detail = "stopped; nothing is rented"
            confirm = (f"Starting this rents {machines_} at "
                       + (f"about ${row['price']:.2f} an hour" if row["price"] is not None
                          else "a price the provider did not give")
                       + " until it is stopped.")
        elif not asked_on:
            value, target, state = True, False, "changing"
            detail = f"stopping; {up + row['stopping']} of {n} still up"
        elif up >= n:
            value, state, retry = True, "ready", None
            detail = f"running; {up} of {n} up at {row['priority']} priority"
            confirm = f"Stopping this ends the work on {machines_}; requests they serve will fail."
        else:
            value, target, state = up > 0, True, "changing"
            waiting = row["allocating"] + row["creating"]
            detail = (f"asked to run; {up} of {n} up, {waiting} being found or started "
                      f"at {row['priority']} priority. The provider gives no time for this.")
            confirm = "Stopping this gives up the wait for a machine." if up == 0 else (
                f"Stopping this ends the work on {up} machine(s); requests they serve will fail.")
    return _entry(
        id=f"group.{name}.run", capability=str(cfg.get("capability") or "rented"),
        group="rented", order=40, label=what,
        help="A rented group of machines. On asks the provider to run it, and it costs "
             "money for every hour it is up; off stops it.",
        kind="toggle", value=value, target=target, retryAfterMs=retry, costs=costs,
        confirm=confirm, state=state, detail=detail, source="default",
        changedAt=(row or {}).get("updated"),
        version=_version("group", name, value, target, state, detail))


def _set_group_run(name: str, body: dict) -> None:
    if body.get("reset") is True:
        raise Refused(422, "no_default", "a rented group has no configured value to go back to; "
                                         'send {"value": true} or {"value": false}')
    on = body.get("value")
    if not isinstance(on, bool):
        raise Refused(422, "bad_value", 'send {"value": true} to run it or {"value": false} to stop it')
    wrong = groups.problem()
    if wrong or groups.row(name) is None:
        raise Refused(409, "unavailable", wrong or "the provider lists no group of this name")
    try:
        groups.run(name, on)
    except Exception as e:                            # noqa: BLE001 — the provider's refusal, as is
        raise Refused(502, "provider_refused",
                      f"the provider did not take the request: {type(e).__name__}: {str(e)[:160]}") from e


def _controls() -> dict:
    """Every control by id: (read, write). The machine and group controls follow the config."""
    found = {"render.active": (_render_active, _set_render_active)}
    for name in sorted(relay.configured_servers()):
        found[f"server.{name}.pool"] = (lambda n=name: _server_pool(n),
                                        lambda body, n=name: _set_server_pool(n, body))
    for name in machines.spec():
        found[f"machine.{name}.use"] = (lambda n=name: _machine_use(n),
                                        lambda body, n=name: _set_machine_use(n, body))
    for name in groups.names():
        found[f"group.{name}.run"] = (lambda n=name: _group_run(n),
                                      lambda body, n=name: _set_group_run(n, body))
    return found


# ── the list and a change ────────────────────────────────────────────────────────

def entries(can_change: bool, reason: str | None) -> list[dict]:
    """Every control, in order, marked with whether this caller may change it."""
    out = [read() | {"canChange": can_change, "cannotChangeReason": None if can_change else reason}
           for read, _ in _controls().values()]
    return sorted(out, key=lambda e: (e["order"], e["id"]))


def change(control_id: str, body) -> dict:
    """Apply one change and return the updated entry. Raises Refused."""
    known = _controls()
    if control_id not in known:
        raise Refused(404, "unknown_control",
                      f"{control_id!r} is not a control; the controls are {sorted(known)}")
    if not isinstance(body, dict):
        raise Refused(422, "bad_body", 'send a JSON object: {"value": ...} or {"reset": true}')
    read, write = known[control_id]
    sent = body.get("version")
    if sent is not None and sent != read()["version"]:
        raise Refused(409, "stale_version",
                      "this control changed since it was read; read it again and retry")
    write(body)
    return read() | {"canChange": True, "cannotChangeReason": None}
