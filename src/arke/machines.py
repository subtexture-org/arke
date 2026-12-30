"""arke.machines — a machine that runs one server at a time, and what it is on.

Some machines can run a picture server or a clip server but not both: one GPU, one
set of memory. Which one runs is a choice a person makes, so it is a control
(`machine.<name>.use`, see controls.py) and not a config edit. Arke makes the change
itself: it waits for the work in hand, stops what runs, starts what was chosen, and
waits until that answers.

    [machines.gpu-box]
    label = "GPU box"
    ssh = ["ssh", "-o", "BatchMode=yes", "gpu-box"]   # how to run a command there
    wait_idle_s = 600        # optional: how long to wait for work in hand
    start_timeout_s = 180    # optional: how long a server may take to answer

    [machines.gpu-box.uses.pictures]
    label = "Pictures (in the pool)"
    start = "cd ~/forge && ./start.sh"
    stop = "pkill -f forge/launch.py"
    probe = "http://192.0.2.10:7860/sdapi/v1/progress"   # GET; 200 means it is up
    render_server = "gpu-box"        # the render server it is, so its job is waited for

    [machines.gpu-box.uses.clips]
    label = "Clips (in the pool)"
    start = "~/comfy/start.sh"
    stop = "pkill -f comfy/main.py"
    probe = "http://192.0.2.10:8188/queue"
    queue_fields = { running = "queue_running", pending = "queue_pending" }

    [machines.gpu-box.uses.mine]
    label = "Clips, for my own use (not in the pool)"
    as = "clips"             # the same server as `clips`: nothing is stopped or started
    pooled = false

A not-pooled use of a picture server (one with `render_server`) keeps that server out
of the render pool while it runs: queued renders wait, and calls made to it directly
still work.

    [machines.gpu-box.uses.pictures-mine]
    label = "Pictures, for my own use (not in the pool)"
    as = "pictures"
    pooled = false

A use that runs several servers lists a probe for each. It counts as running while
any of them answers (so a switch away stops all of it) and as started once all do:

    [machines.gpu-box.uses.import]
    label = "Import: captions and embeddings"
    start = "~/gpu-box/import-mode.sh start"     # starts only what is not running
    stop = "~/gpu-box/import-mode.sh stop"
    probe = ["http://192.0.2.10:8000/healthz", "http://192.0.2.10:8010/healthz"]

`start` and `stop` are run as `ssh ... "<command>"`, with the command passed as one
argument. They come from this config and nowhere else: a request names a use, never
a command. "off" is always a choice and stops whatever runs.

A use is offered to callers only by what refers to it. A generation server is in
its kind's table while its machine is on the named use:

    [gen.kinds.ltx.servers.gpu-box]
    url = "http://192.0.2.10:8188"
    when = { machine = "gpu-box", use = "clips" }

The choice is kept in <state>/arke/machines.json. What the control reports is what
answers on the machine, so a machine that was restarted, or changed by hand, shows
as it is and not as it was last set.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from . import config, paths

OFF = "off"
_PROBE_TIMEOUT_S = 2.0
_PROBE_CACHE_S = 3.0
_COMMAND_TIMEOUT_S = 90.0
_POLL_S = 2.0

_guard = threading.Lock()
_changing: dict[str, dict] = {}        # machine → {"target", "step"}
_failed: dict[str, str] = {}           # machine → why its last change did not finish
_seen: dict[str, tuple[float, dict]] = {}   # probe url → (when, {"up", "doc"})


class Problem(Exception):
    """A change that stopped part way; the message is for a person."""


# ── config ───────────────────────────────────────────────────────────────────────

def spec() -> dict[str, dict]:
    s = config.get("machines", default=None)
    return {str(k): v for k, v in s.items() if isinstance(v, dict)} if isinstance(s, dict) else {}


def uses(machine: str) -> dict[str, dict]:
    u = (spec().get(machine) or {}).get("uses")
    return {str(k): v for k, v in u.items() if isinstance(v, dict)} if isinstance(u, dict) else {}


def _server(machine: str, use: str) -> str:
    """The use that holds the start, stop and probe for `use`: itself, or its `as`."""
    return str(uses(machine).get(use, {}).get("as") or use)


def label(machine: str, use: str) -> str:
    if use == OFF:
        return "Nothing running"
    return str(uses(machine).get(use, {}).get("label") or use)


def problem(machine: str) -> str | None:
    """Why this machine's control cannot work, or None."""
    m = spec().get(machine) or {}
    ssh = m.get("ssh")
    if not (isinstance(ssh, list) and ssh and all(isinstance(a, str) for a in ssh)):
        return f"machines.{machine}.ssh is not set: it is the command that reaches the machine"
    us = uses(machine)
    if not us:
        return f"machines.{machine}.uses is empty"
    for name in us:
        s = us.get(_server(machine, name))
        if s is None:
            return f"machines.{machine}.uses.{name}.as names {us[name].get('as')!r}, which is not a use"
        missing = [k for k in ("start", "stop", "probe") if not s.get(k)]
        if missing:
            return f"machines.{machine}.uses.{_server(machine, name)} lacks {', '.join(missing)}"
    return None


# ── the stored choice ────────────────────────────────────────────────────────────

def _read() -> dict:
    try:
        doc = json.loads(paths.machines_file().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"arke: WARNING, ignoring unreadable {paths.machines_file()} "
              f"({type(e).__name__}: {e})", file=sys.stderr)
        return {}
    return doc if isinstance(doc, dict) else {}


def stored(machine: str) -> tuple[str | None, str | None]:
    """(use, when it was set) as a control last left it; (None, None) when never set."""
    row = _read().get(machine)
    if not isinstance(row, dict) or not row.get("use"):
        return None, None
    use = str(row["use"])
    if use != OFF and use not in uses(machine):
        return None, None                              # the config no longer has it
    return use, row.get("setAt")


def _store(machine: str, use: str | None) -> None:
    doc = _read()
    if use is None:
        doc.pop(machine, None)
    else:
        doc[machine] = {"use": use, "setAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    path = paths.machines_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    tmp.replace(path)


def forget(machine: str) -> None:
    """Drop the stored choice. Nothing on the machine is stopped or started."""
    _store(machine, None)
    with _guard:
        _failed.pop(machine, None)


# ── what the machine is doing ────────────────────────────────────────────────────

def _get(url: str) -> dict:
    """One probe: {"up": bool, "doc": decoded JSON or None}. Never raises."""
    try:
        with urllib.request.urlopen(url, timeout=_PROBE_TIMEOUT_S) as r:
            raw = r.read()
            try:
                return {"up": r.status == 200, "doc": json.loads(raw)}
            except ValueError:
                return {"up": r.status == 200, "doc": None}
    except (urllib.error.URLError, OSError, ValueError):
        return {"up": False, "doc": None}


def _probe(url: str, *, fresh: bool = False) -> dict:
    now = time.monotonic()
    with _guard:
        hit = _seen.get(url)
    if hit and not fresh and now - hit[0] < _PROBE_CACHE_S:
        return hit[1]
    got = _get(url)
    with _guard:
        _seen[url] = (now, got)
    return got


def _probes(use: dict) -> list[str]:
    """A use's probe urls: `probe` is one url or a list of them."""
    p = use.get("probe")
    return [str(u) for u in p] if isinstance(p, list) else [str(p)] if p else []


def _any_up(use: dict, *, fresh: bool = False) -> bool:
    return any(_probe(u, fresh=fresh)["up"] for u in _probes(use))


def _all_up(use: dict, *, fresh: bool = False) -> bool:
    urls = _probes(use)
    return bool(urls) and all(_probe(u, fresh=fresh)["up"] for u in urls)


def running(machine: str, *, fresh: bool = False) -> list[str]:
    """The servers answering on the machine, by the use that holds their probe. A use
    with several probes counts while any of them answers."""
    us = uses(machine)
    return [name for name, u in us.items()
            if _server(machine, name) == name and _any_up(u, fresh=fresh)]


def current(machine: str, *, fresh: bool = False) -> str:
    """The use the machine is on, judged by what answers. A server no control started
    counts as its not-pooled use when it has one, so it is not offered to anyone."""
    up = running(machine, fresh=fresh)
    if not up:
        return OFF
    chosen, _ = stored(machine)
    if chosen and chosen != OFF and _server(machine, chosen) in up:
        return chosen
    us = uses(machine)
    on = [n for n in us if _server(machine, n) == up[0]]
    private = [n for n in on if us[n].get("pooled") is False]
    return (private or on)[0]


def withheld(render_server: str) -> bool:
    """Whether a control put a machine on a not-pooled use of the server named
    `render_server` (a `pictures-mine` beside `pictures`): the server runs, and the
    render pool leaves it out, so queued work does not reach it."""
    for m in spec():
        chosen = stored(m)[0]
        us = uses(m)
        if not chosen or chosen not in us or us[chosen].get("pooled") is not False:
            continue
        if str(us.get(_server(m, chosen), {}).get("render_server") or "") == render_server:
            return True
    return False


def in_use(machine: str, use: str) -> bool:
    """Whether a control put the machine on `use` and it is not being moved off it.
    What refers to a use (a generation server's `when`) is offered only then."""
    with _guard:
        if machine in _changing:
            return False
    return stored(machine)[0] == use


def changing(machine: str) -> dict | None:
    with _guard:
        row = _changing.get(machine)
        return dict(row) if row else None


def failed(machine: str) -> str | None:
    with _guard:
        return _failed.get(machine)


# ── a change ─────────────────────────────────────────────────────────────────────

def _ssh(machine: str, command: str) -> None:
    """Run one configured command on the machine. Raises Problem when it cannot be
    run or does not come back; its exit status is not judged, the probe is."""
    argv = [*spec()[machine]["ssh"], command]
    try:
        subprocess.run(argv, capture_output=True, timeout=_COMMAND_TIMEOUT_S,
                       stdin=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        raise Problem(f"a command on {machine} did not return within "
                      f"{_COMMAND_TIMEOUT_S:g} s") from None
    except OSError as e:
        raise Problem(f"could not run {argv[0]!r} to reach {machine}: {e}") from None


def _queue(use: dict, doc) -> int | None:
    """Jobs running plus waiting, from a probe's body; None when it does not say."""
    fields = use.get("queue_fields")
    if not isinstance(fields, dict) or not isinstance(doc, dict):
        return None
    total = 0
    for key in ("running", "pending"):
        v = doc.get(fields.get(key))
        total += len(v) if isinstance(v, list) else v if isinstance(v, int) else 0
    return total


def _wait(until, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if until():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def _step(machine: str, text: str) -> None:
    with _guard:
        if machine in _changing:
            _changing[machine]["step"] = text
    print(f"arke-machine {machine}: {text}", file=sys.stderr)


def _move(machine: str, target: str) -> None:
    """Stop what runs and start what was chosen. Raises Problem; nothing is stopped
    before the work in hand has finished."""
    from . import relay
    m, us = spec()[machine], uses(machine)
    wait_idle = float(m.get("wait_idle_s", 600))
    want = None if target == OFF else _server(machine, target)
    held = []
    try:
        for name in [n for n in running(machine, fresh=True) if n != want]:
            use, what = us[name], label(machine, name)
            _step(machine, f"waiting for {what} to finish its work")
            if use.get("render_server"):
                lock = relay._lock_for(str(use["render_server"]))
                if not lock.acquire(timeout=wait_idle):
                    raise Problem(f"{what} was still rendering after {wait_idle:g} s; "
                                  "nothing was stopped")
                held.append(lock)                     # no new render reaches it now
            probe = _probes(use)[0]                   # the one whose body tells the queue
            if not _wait(lambda: not _queue(use, _probe(probe, fresh=True)["doc"]), wait_idle):
                left = _queue(use, _probe(probe, fresh=True)["doc"])
                raise Problem(f"{what} still had {left} job(s) running or waiting after "
                              f"{wait_idle:g} s; nothing was stopped")
            _step(machine, f"stopping {what}")
            _ssh(machine, str(use["stop"]))
            if not _wait(lambda: not _any_up(use, fresh=True), 60):
                raise Problem(f"{what} still answers after its stop command")
        if want is not None and not _all_up(us[want], fresh=True):
            use, what = us[want], label(machine, target)
            _step(machine, f"starting {what}")
            _ssh(machine, str(use["start"]))
            timeout = float(m.get("start_timeout_s", 180))
            if not _wait(lambda: _all_up(use, fresh=True), timeout):
                down = [u for u in _probes(use) if not _probe(u, fresh=True)["up"]]
                raise Problem(f"{what} was started but did not answer at {', '.join(down)} "
                              f"within {timeout:g} s")
    finally:
        for lock in held:
            lock.release()


def _run(machine: str, target: str) -> None:
    try:
        _move(machine, target)
        _store(machine, target)
        with _guard:
            _failed.pop(machine, None)
        print(f"arke-machine {machine}: now on {target}", file=sys.stderr)
    except Problem as e:
        with _guard:
            _failed[machine] = str(e)
        print(f"arke-machine {machine}: change to {target} FAILED: {e}", file=sys.stderr)
    except Exception as e:                            # noqa: BLE001 — the thread must report
        with _guard:
            _failed[machine] = f"{type(e).__name__}: {e}"[:200]
        print(f"arke-machine {machine}: change to {target} FAILED {type(e).__name__}: {e}",
              file=sys.stderr)
    finally:
        with _guard:
            _changing.pop(machine, None)
            _seen.clear()
        try:
            from . import gen
            gen.refresh()                             # the tables follow at once
        except Exception as e:                        # noqa: BLE001
            print(f"arke-machine {machine}: gen refresh FAILED {type(e).__name__}: {e}",
                  file=sys.stderr)


def _spawn(machine: str, target: str) -> None:
    threading.Thread(target=_run, args=(machine, target), name=f"machine-{machine}",
                     daemon=True).start()


def change(machine: str, target: str) -> bool:
    """Begin moving the machine to `target`. False when a change is already under
    way. The caller has checked that `target` is a use or "off"."""
    with _guard:
        if machine in _changing:
            return False
        _changing[machine] = {"target": target, "step": "starting"}
        _failed.pop(machine, None)
    _spawn(machine, target)
    return True
