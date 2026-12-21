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

from . import relay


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


_CONTROLS = {"render.active": (_render_active, _set_render_active)}


# ── the list and a change ────────────────────────────────────────────────────────

def entries(can_change: bool, reason: str | None) -> list[dict]:
    """Every control, in order, marked with whether this caller may change it."""
    out = [read() | {"canChange": can_change, "cannotChangeReason": None if can_change else reason}
           for read, _ in _CONTROLS.values()]
    return sorted(out, key=lambda e: e["order"])


def change(control_id: str, body) -> dict:
    """Apply one change and return the updated entry. Raises Refused."""
    if control_id not in _CONTROLS:
        raise Refused(404, "unknown_control",
                      f"{control_id!r} is not a control; the controls are {sorted(_CONTROLS)}")
    if not isinstance(body, dict):
        raise Refused(422, "bad_body", 'send a JSON object: {"value": ...} or {"reset": true}')
    read, write = _CONTROLS[control_id]
    sent = body.get("version")
    if sent is not None and sent != read()["version"]:
        raise Refused(409, "stale_version",
                      "this control changed since it was read; read it again and retry")
    write(body)
    return read() | {"canChange": True, "cannotChangeReason": None}
