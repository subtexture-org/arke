"""arke.groups — rented container groups a person can start and stop.

A rented group costs money for every hour it runs, so starting one is a person's
choice. Each group listed here has a control, `group.<name>.run` (see controls.py),
that shows what it costs, starts or stops it at the provider, and reports what the
provider says is really happening: asked to run, machines being found, machines up.

    [rented_groups]
    org = "<salad organization>"
    project = "<salad project>"
    api_key_file = "salad-api-key"
    refresh_seconds = 30               # optional

    [rented_groups.groups.forge-big]
    label = "Rented picture servers"   # optional
    capability = "pictures"            # optional: the row a page puts it on

Only the groups listed are read or changed. The provider keeps the state; Arke
stores none. The price is the provider's GPU price for the group's priority, times
its replicas; CPU and memory add a little that is not counted.

A background thread reads the listed groups. Nothing here starts or stops a group
except a change to its control.
"""
from __future__ import annotations

import sys
import threading
import time

from . import config, salad

_PRICES_EVERY_S = 3600.0

_guard = threading.Lock()
_rows: dict[str, dict] = {}            # group → what the provider last said
_error: str | None = None              # why the last read failed, if it did
_prices: dict[str, dict[str, float]] = {}   # gpu class id → {priority: dollars per hour}
_prices_at = 0.0
_thread: threading.Thread | None = None


def spec() -> dict:
    s = config.get("rented_groups", default=None)
    return s if isinstance(s, dict) else {}


def names() -> dict[str, dict]:
    g = spec().get("groups")
    return {str(k): (v if isinstance(v, dict) else {}) for k, v in g.items()} if isinstance(g, dict) else {}


def problem() -> str | None:
    """Why no group can be read, or None."""
    s = spec()
    missing = [k for k in ("org", "project", "api_key_file") if not s.get(k)]
    if missing:
        return "rented_groups lacks " + ", ".join(missing)
    with _guard:
        return _error


def _price(group: dict) -> float | None:
    """Dollars per hour for the whole group while it runs, or None when unknown."""
    priority = group.get("priority") or "low"
    classes = (group.get("container") or {}).get("resources", {}).get("gpu_classes") or []
    found = [_prices[c][priority] for c in classes if priority in _prices.get(c, {})]
    if not found:
        return None
    return round(sum(found) / len(found) * int(group.get("replicas") or 1), 3)


def _row(group: dict) -> dict:
    state = group.get("current_state") or {}
    counts = state.get("instance_status_counts") or {}
    return {"status": str(state.get("status") or "unknown"),
            "replicas": int(group.get("replicas") or 1),
            "running": int(counts.get("running_count") or 0),
            "allocating": int(counts.get("allocating_count") or 0),
            "creating": int(counts.get("creating_count") or 0),
            "stopping": int(counts.get("stopping_count") or 0),
            "priority": str(group.get("priority") or "low"),
            "updated": group.get("update_time"),
            "price": _price(group)}


def refresh() -> None:
    """Read every listed group once."""
    global _error, _prices, _prices_at
    s, wanted = spec(), names()
    if not wanted or any(not s.get(k) for k in ("org", "project", "api_key_file")):
        return
    try:
        key = salad.read_key(s["api_key_file"])
        if time.monotonic() - _prices_at > _PRICES_EVERY_S or not _prices:
            _prices = {c["id"]: {p["priority"]: float(p["price"]) for p in c.get("prices") or []}
                       for c in salad.gpu_classes(s["org"], key)}
            _prices_at = time.monotonic()
        found = {g["name"]: _row(g) for g in salad.groups(s["org"], s["project"], key)
                 if g.get("name") in wanted}
    except Exception as e:                            # noqa: BLE001 — reported, never raised
        with _guard:
            _error = f"the provider could not be read: {type(e).__name__}: {str(e)[:120]}"
        print(f"arke-groups read FAILED {type(e).__name__}: {str(e)[:160]}", file=sys.stderr)
        return
    with _guard:
        _error = None
        _rows.clear()
        _rows.update(found)


def row(name: str) -> dict | None:
    with _guard:
        r = _rows.get(name)
        return dict(r) if r else None


def run(name: str, on: bool) -> None:
    """Ask the provider to start or stop one listed group, then read it again."""
    s = spec()
    key = salad.read_key(s["api_key_file"])
    salad.post(s["org"], f"projects/{s['project']}/containers/{name}/{'start' if on else 'stop'}", key)
    print(f"arke-groups {name}: asked to {'start' if on else 'stop'}", file=sys.stderr)
    refresh()


def _loop() -> None:
    while True:
        try:
            refresh()
        except Exception as e:                        # noqa: BLE001
            print(f"arke-groups FAILED {type(e).__name__}: {str(e)[:160]}", file=sys.stderr)
        time.sleep(float(spec().get("refresh_seconds") or 30))


def start() -> None:
    global _thread
    if _thread is None and names():
        _thread = threading.Thread(target=_loop, name="rented-groups", daemon=True)
        _thread.start()
