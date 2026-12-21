"""arke.daemon — running, starting, stopping and inspecting the Arke process.

One Arke per machine: the per-server one-job locks live in the process, so two
processes would break the one-job-per-server rule. `run` records its pid in
<state>/subtexture/run/arke.pid and refuses to start while another Arke is alive.
`stop` signals only a process it has confirmed to be Arke by its command line.

The log, <state>/subtexture/logs/arke.log, caps itself: when it reaches LOG_CAP_BYTES
it is renamed to arke.log.1 (replacing the previous one) and a new file is begun.
"""
from __future__ import annotations

import datetime
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from . import __version__, config, paths

LOG_CAP_BYTES = 50 * 1024 * 1024
DRAIN_S = 150            # how long stop waits for in-flight renders before SIGKILL
START_WAIT_S = 60        # how long start waits for health to answer
EXIT_NOT_RUNNING = 3


class CappedLog:
    """An append-only text log that rotates itself at `cap` bytes, keeping one old
    file. Safe to write from several threads."""

    def __init__(self, path, cap: int = LOG_CAP_BYTES) -> None:
        self.path, self.cap = path, cap
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._open()

    def _open(self) -> None:
        self._f = open(self.path, "a", buffering=1, errors="replace")
        self._size = os.path.getsize(self.path)

    def write(self, text: str) -> int:
        with self._lock:
            n = len(text.encode("utf-8", "replace"))
            if self._size and self._size + n > self.cap:
                self._f.close()
                os.replace(self.path, str(self.path) + ".1")
                self._open()
            self._f.write(text)
            self._f.flush()
            self._size += n
        return len(text)

    def flush(self) -> None:
        with self._lock:
            self._f.flush()

    def isatty(self) -> bool:
        return False


class _Tee:
    """Write to the console and to the log."""

    def __init__(self, stream, log) -> None:
        self._stream, self._log = stream, log

    def write(self, text: str) -> int:
        self._stream.write(text)
        self._log.write(text)
        return len(text)

    def flush(self) -> None:
        self._stream.flush()
        self._log.flush()

    def isatty(self) -> bool:
        return False


# ── which process is Arke ────────────────────────────────────────────────────────

def is_arke_command(command: str) -> bool:
    """Is this command line an Arke process? True for the `arke` console script
    (run directly or by a Python interpreter) and for `python -m arke...`. A command
    that merely mentions a path ending in arke is not one."""
    tokens = command.split()
    if not tokens:
        return False
    if os.path.basename(tokens[0]) == "arke":
        return True
    if not os.path.basename(tokens[0]).lower().startswith("python"):
        return False
    rest = tokens[1:]
    while rest and rest[0].startswith("-") and rest[0] not in ("-m", "-c"):
        rest = rest[1:]
    if not rest:
        return False
    if rest[0] == "-m":
        return len(rest) > 1 and rest[1].split(".")[0] == "arke"
    return os.path.basename(rest[0]) == "arke"


def command_of(pid: int) -> str | None:
    """The command line of a live process, or None when there is no such process."""
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _pid_from_file() -> int | None:
    try:
        return int(paths.pid_file().read_text().strip())
    except (OSError, ValueError):
        return None


def _port_owner(port: int) -> int | None:
    """The pid listening on the port, when `lsof` is present and names one."""
    try:
        out = subprocess.run(["lsof", "-nP", f"-tiTCP:{port}", "-sTCP:LISTEN"],
                             capture_output=True, text=True, timeout=10).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return int(out[0]) if out and out[0].isdigit() else None


def running_pid() -> int | None:
    """The pid of the running Arke, or None. The pid file is believed only when that
    process is alive and its command line is Arke's; failing that, the owner of the
    port is, under the same test (an Arke started by a version that wrote no pid
    file)."""
    pid = _pid_from_file()
    if pid and pid != os.getpid() and _alive(pid) and is_arke_command(command_of(pid) or ""):
        return pid
    owner = _port_owner(config.port())
    if owner and owner != os.getpid() and is_arke_command(command_of(owner) or ""):
        return owner
    return None


def _clear_pid_file(only_pid: int | None = None) -> None:
    try:
        if only_pid is None or _pid_from_file() == only_pid:
            paths.pid_file().unlink()
    except OSError:
        pass


# ── health ───────────────────────────────────────────────────────────────────────

def base_url() -> str:
    bind = str(config.get("server", "bind", default="127.0.0.1"))
    host = "127.0.0.1" if bind in ("0.0.0.0", "::", "") else bind
    return f"http://{host}:{config.port()}"


def fetch_health(timeout: float = 2.0) -> dict | None:
    """The running Arke's health body, or None when nothing answers 200."""
    for route in ("/arke/health", "/health"):
        try:
            with urllib.request.urlopen(base_url() + route, timeout=timeout) as r:
                if r.status == 200:
                    doc = json.loads(r.read())
                    if isinstance(doc, dict):
                        return doc
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return None


# ── run ──────────────────────────────────────────────────────────────────────────

def run() -> int:
    """Serve in the foreground until signalled."""
    import uvicorn
    from . import relay, server

    other = running_pid()
    if other:
        print(f"arke: already running (pid {other}); `arke daemon stop` ends it",
              file=sys.stderr)
        return 1
    path = paths.log_file()
    try:
        log = CappedLog(path)
        if sys.stderr.isatty():
            sys.stdout = _Tee(sys.stdout, log)
            sys.stderr = _Tee(sys.stderr, log)
        else:
            # Detached: the log is the only place output goes.
            sys.stdout = sys.stderr = log
        print(f"=== arke {__version__} start "
              f"{datetime.datetime.now(datetime.timezone.utc).isoformat()} "
              f"pid {os.getpid()} → {path}", file=sys.stderr)
    except OSError as e:
        print(f"arke: WARNING, cannot open log {path} ({e}); console only", file=sys.stderr)
    pid_path = paths.pid_file()
    try:
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(f"{os.getpid()}\n")
    except OSError as e:
        print(f"arke: WARNING, cannot write {pid_path} ({e})", file=sys.stderr)
    bind = str(config.get("server", "bind", default="127.0.0.1"))
    port = config.port()
    print(f"arke: config {config.source() or 'packaged defaults only'}", file=sys.stderr)
    if relay.active_name():
        print(f"arke: fronting {relay.active_name()!r} "
              f"({relay.servers().get(relay.active_name())}) on {bind}:{port}", file=sys.stderr)
    else:
        print(f"arke: no active render server; listening on {bind}:{port}. "
              f"Configure one in {config.config_file()}", file=sys.stderr)
    try:
        uvicorn.run(server.app, host=bind, port=port, log_level="warning")
    finally:
        _clear_pid_file(only_pid=os.getpid())
    return 0


# ── start ────────────────────────────────────────────────────────────────────────

def _spawn(log_path):
    """Launch `arke daemon run` detached, its console output appended to the log."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a") as out:
        return subprocess.Popen([sys.executable, "-m", "arke.cli", "daemon", "run"],
                                stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)


def _log_tail(lines: int = 20) -> str:
    try:
        with open(paths.log_file(), errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError:
        return ""


def start(wait_s: float = START_WAIT_S) -> int:
    """Start Arke detached and wait until its health route answers 200."""
    other = running_pid()
    if other:
        print(f"arke: already running (pid {other}); not starting a second one. "
              f"`arke daemon restart` replaces it", file=sys.stderr)
        return 1
    child = _spawn(paths.log_file())
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if child.poll() is not None:
            print(f"arke: exited with status {child.returncode} before answering. "
                  f"Last lines of {paths.log_file()}:\n{_log_tail()}", file=sys.stderr)
            return 1
        if fetch_health(timeout=1.0) is not None:
            print(f"arke: running (pid {child.pid}) at {base_url()}, log {paths.log_file()}")
            return 0
        time.sleep(0.2)
    print(f"arke: pid {child.pid} did not answer {base_url()}/arke/health within "
          f"{wait_s:.0f}s. Last lines of {paths.log_file()}:\n{_log_tail()}", file=sys.stderr)
    return 1


# ── stop ─────────────────────────────────────────────────────────────────────────

def stop(drain_s: float = DRAIN_S) -> int:
    """End the running Arke and wait for the PROCESS to exit, not the port: the
    server drops its listener the moment SIGTERM lands and keeps the process alive
    until in-flight renders finish. After `drain_s`, SIGKILL."""
    pid = running_pid()
    if pid is None:
        stale = _pid_from_file()
        if stale and _alive(stale) and stale != os.getpid():
            print(f"arke: {paths.pid_file()} names pid {stale}, which is not an Arke "
                  f"process ({command_of(stale)!r}); leaving it alone", file=sys.stderr)
        _clear_pid_file()
        print("arke: not running")
        return 0
    print(f"arke: stopping pid {pid}...")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        _clear_pid_file(only_pid=pid)
        return 0
    deadline = time.monotonic() + drain_s
    t0 = time.monotonic()
    while time.monotonic() < deadline:
        if not _gone(pid):
            time.sleep(0.2)
            continue
        print(f"arke: pid {pid} exited after {time.monotonic() - t0:.0f}s")
        _clear_pid_file(only_pid=pid)
        return 0
    print(f"arke: pid {pid} still draining after {drain_s:.0f}s, SIGKILL", file=sys.stderr)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    for _ in range(50):
        if _gone(pid):
            _clear_pid_file(only_pid=pid)
            return 0
        time.sleep(0.2)
    print(f"arke: ERROR, pid {pid} survived SIGKILL", file=sys.stderr)
    return 1


def _gone(pid: int) -> bool:
    """Has the process exited? A child of this process that has exited but not been
    reaped still has a pid, so reap it if it is ours."""
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            return True
    except ChildProcessError:
        pass
    except OSError:
        pass
    return not _alive(pid)


# ── status ───────────────────────────────────────────────────────────────────────

def summary(health: dict) -> str:
    """A few human lines from a health body."""
    up = health.get("uptimeSeconds")
    lines = [f"arke {health.get('version', '?')} running, pid {health.get('pid', '?')}, "
             f"up {_span(up) if up is not None else '?'}, at {base_url()}"]
    lines.append(f"  auth     {health.get('authMode', '?')}")
    lines.append(f"  config   {health.get('configFile') or 'packaged defaults only'}")
    active = health.get("active")
    lines.append(f"  active   {active or 'none configured'}"
                 + (f" ({health['active_url']})" if health.get("active_url") else ""))
    rows = health.get("renderServers") or []
    if rows:
        words = {True: "answering", False: "NOT answering", None: "not yet asked"}
        for r in rows:
            detail = r.get("lastError") if r.get("reachable") is False else None
            lines.append(f"  server   {r['name']}  {words[r.get('reachable')]}  {r.get('url')}"
                         + (f"  ({detail})" if detail else ""))
    else:
        lines.append("  server   none configured")
    for kind, k in (health.get("gen") or {}).items():
        lines.append(f"  gen      {kind}  {k.get('up')}/{k.get('servers')} servers up"
                     + ("" if k.get("forward", True) else "  (listing only)"))
    two = health.get("last2h") or {}
    lines.append(f"  last 2h  {two.get('processed', 0)} answered, {two.get('failed', 0)} failed"
                 + (f", mean {two['meanMs']} ms" if two.get("meanMs") is not None else ""))
    lines.append(f"  log      {paths.log_file()}")
    return "\n".join(lines)


def _span(seconds: float) -> str:
    s = int(seconds)
    if s < 120:
        return f"{s}s"
    if s < 7200:
        return f"{s // 60}m"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def status(as_json: bool = False) -> int:
    """Report on the running Arke from its health route. Exit status 0 when it is
    running, 3 when it is not."""
    health = fetch_health()
    if health is None:
        if as_json:
            print(json.dumps({"ok": False, "service": "arke", "running": False}))
        else:
            pid = running_pid()
            print("arke: not running" if pid is None
                  else f"arke: pid {pid} is alive but {base_url()} does not answer")
        return EXIT_NOT_RUNNING
    print(json.dumps(health) if as_json else summary(health))
    return 0


# ── controls ─────────────────────────────────────────────────────────────────────

def _own_token(change: bool) -> str | None:
    """A token for a command that was given none: the machine owner's from git-lex,
    and for a read, this session's own when that is refused. git-lex gives the
    owner's to a person at a terminal and refuses inside an agent's session. None
    when git-lex is not installed or gives neither; the request then goes without."""
    import subprocess
    for extra in (["--owner"],) if change else (["--owner"], []):
        try:
            r = subprocess.run(["git", "lex", "identity", "token", *extra], capture_output=True,
                               text=True, timeout=15, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        token = r.stdout.strip()
        if r.returncode == 0 and token and len(token.split()) == 1:
            return token
    return None


def _call(method: str, route: str, body: dict | None, token: str | None) -> tuple[int, object]:
    """One request to the running Arke: (status, decoded JSON body). Status 0 when
    nothing answers."""
    token = token or os.environ.get("SUBTEXTURE_TOKEN") or _own_token(method != "GET")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base_url() + route, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def _typed(value: str):
    """A command-line value as a control takes it: on/off for a toggle, else the text."""
    return {"on": True, "true": True, "off": False, "false": False}.get(value.lower(), value)


def _control_line(e: dict) -> str:
    value = "on" if e["value"] is True else "off" if e["value"] is False else (e["value"] or "none")
    line = f"{e['id']:<28} {str(value):<16} {e['state']:<12} {e['detail']}"
    if e.get("options"):
        names = [str(o["value"]) + (" (unavailable)" if o.get("disabled") else "")
                 for o in e["options"]]
        line += f"\n{'':<28} choices: {', '.join(names)}"
    if not e["canChange"]:
        line += f"\n{'':<28} you cannot change this: {e['cannotChangeReason']}"
    return line


def controls(as_json: bool = False, token: str | None = None) -> int:
    """Print the running Arke's controls. Exit 0, or 3 when Arke is not running."""
    status, doc = _call("GET", "/arke/controls", None, token)
    if status != 200 or not isinstance(doc, dict):
        print("arke: not running" if status == 0
              else f"arke: the controls list was refused ({status}): {doc}", file=sys.stderr)
        return EXIT_NOT_RUNNING if status == 0 else 1
    if as_json:
        print(json.dumps(doc))
    else:
        print(f"{'control':<28} {'value':<16} {'state':<12} detail")
        for e in doc["controls"]:
            print(_control_line(e))
    return 0


def set_control(control_id: str, value: str | None, *, reset: bool = False,
                token: str | None = None) -> int:
    """Change one control on the running Arke and print how it stands afterwards."""
    body = {"reset": True} if reset else {"value": _typed(value or "")}
    status, doc = _call("POST", "/arke/controls/" + control_id, body, token)
    if status == 0:
        print("arke: not running", file=sys.stderr)
        return EXIT_NOT_RUNNING
    if status not in (200, 202) or not isinstance(doc, dict):
        why = (doc or {}).get("detail") or (doc or {}).get("error") if isinstance(doc, dict) else doc
        print(f"arke: not changed ({status}): {why}", file=sys.stderr)
        return 1
    print(_control_line(doc))
    return 0
