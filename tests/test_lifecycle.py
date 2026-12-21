"""The command line, the pid file, the self-capping log, start/stop/status. The
integration tests start a real Arke on a free port with temporary directories."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """Temporary config (a free port) and state; returns (port, state dir, env)."""
    from arke import config
    port = _free_port()
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"[server]\nport = {port}\n")
    monkeypatch.setenv("ARKE_CONFIG", str(cfg))
    monkeypatch.setenv("SUBTEXTURE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SUBTEXTURE_CONFIG_DIR", str(tmp_path / "subtexture"))
    monkeypatch.setattr(config, "_cache", None)
    config.load(force=True)
    return port, tmp_path / "state", dict(os.environ)


def _arke(env, *args, timeout=60):
    return subprocess.run([sys.executable, "-m", "arke.cli", *args], env=env,
                          capture_output=True, text=True, timeout=timeout)


def test_help_and_version():
    from arke import __version__
    out = subprocess.run([sys.executable, "-m", "arke.cli", "--version"],
                         capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == f"arke {__version__}"
    out = subprocess.run([sys.executable, "-m", "arke.cli", "--help"],
                         capture_output=True, text=True)
    assert out.returncode == 0
    for word in ("daemon", "start", "stop", "status"):
        assert word in out.stdout
    out = subprocess.run([sys.executable, "-m", "arke.cli", "daemon", "--help"],
                         capture_output=True, text=True)
    for word in ("run", "start", "stop", "restart", "status"):
        assert word in out.stdout
    assert subprocess.run([sys.executable, "-m", "arke.cli"], capture_output=True).returncode == 2
    assert subprocess.run([sys.executable, "-m", "arke.cli", "bogus"], capture_output=True).returncode == 2


def test_short_forms_map_to_the_daemon_actions(monkeypatch):
    from arke import cli, daemon
    calls = []
    monkeypatch.setattr(daemon, "run", lambda: calls.append("run") or 0)
    monkeypatch.setattr(daemon, "start", lambda wait: calls.append(("start", wait)) or 0)
    monkeypatch.setattr(daemon, "stop", lambda drain=daemon.DRAIN_S: calls.append(("stop", drain)) or 0)
    monkeypatch.setattr(daemon, "status", lambda as_json=False: calls.append(("status", as_json)) or 3)
    codes = []
    for argv in (["run"], ["daemon", "run"], ["stop"], ["daemon", "stop", "--timeout", "5"],
                 ["status"], ["daemon", "status", "--json"], ["daemon", "start"], ["start"],
                 ["start", "--timeout", "9"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        codes.append(e.value.code)
    assert calls == ["run", "run", ("stop", 150), ("stop", 5.0), ("status", False),
                     ("status", True), ("start", 60), ("start", 60), ("start", 9.0)]
    assert codes == [0, 0, 0, 0, 3, 3, 0, 0, 0]


def test_paths_for_pid_log_and_samples(tmp_path, monkeypatch):
    from arke import fleet_sampler, paths
    monkeypatch.setenv("SUBTEXTURE_STATE_DIR", str(tmp_path / "s"))
    assert paths.pid_file() == tmp_path / "s/run/arke.pid"
    assert paths.log_file() == tmp_path / "s/logs/arke.log"
    assert paths.rotated_log_file() == tmp_path / "s/logs/arke.log.1"
    assert fleet_sampler.samples_path() == tmp_path / "s/arke/fleet-samples.csv"
    monkeypatch.delenv("SUBTEXTURE_STATE_DIR")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "x"))
    assert paths.pid_file() == tmp_path / "x/subtexture/run/arke.pid"
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    assert paths.log_file() == tmp_path / "h/.local/state/subtexture/logs/arke.log"


def test_the_log_caps_itself_keeping_one_old_file(tmp_path):
    from arke.daemon import CappedLog
    path = tmp_path / "logs" / "arke.log"
    log = CappedLog(path, cap=100)
    for i in range(10):
        log.write(f"line {i:02d} " + "x" * 30 + "\n")          # 39 bytes each
    old = Path(str(path) + ".1")
    assert path.stat().st_size <= 100 and old.stat().st_size <= 100
    assert sorted(p.name for p in path.parent.iterdir()) == ["arke.log", "arke.log.1"]
    assert path.read_text().splitlines()[-1].startswith("line 09")
    assert old.read_text().splitlines()[-1] < path.read_text().splitlines()[0]
    # reopening continues the same file and keeps counting
    again = CappedLog(path, cap=100)
    again.write("y" * 90 + "\n")
    assert path.read_text() == "y" * 90 + "\n"


@pytest.mark.parametrize("command,want", [
    ("/home/u/.local/bin/arke start", True),
    ("/venv/bin/python /venv/bin/arke daemon run", True),
    ("/venv/bin/python3.13 -u -m arke.cli daemon run", True),
    ("/usr/bin/Python -m arke", True),
    ("arke daemon run", True),
    ("vim /src/arke", False),
    ("/venv/bin/python /src/arke/tool.py", False),
    ("/venv/bin/python -m http.server 7407", False),
    ("/venv/bin/python -c pass arke", False),
    ("sleep 600", False),
    ("", False),
])
def test_only_an_arke_command_line_counts(command, want):
    from arke.daemon import is_arke_command
    assert is_arke_command(command) is want


def test_stop_leaves_a_process_that_is_not_arke_alone(rig, capsys):
    from arke import daemon, paths
    other = subprocess.Popen(["sleep", "60"])
    try:
        paths.pid_file().parent.mkdir(parents=True)
        paths.pid_file().write_text(f"{other.pid}\n")
        assert daemon.running_pid() is None
        assert daemon.stop(drain_s=2) == 0
        assert other.poll() is None                              # still alive
        assert "not an Arke process" in capsys.readouterr().err
        assert not paths.pid_file().exists()
    finally:
        other.kill()
        other.wait()


def test_start_reports_the_log_tail_when_the_process_dies(rig, monkeypatch, capsys):
    from arke import daemon

    def spawn(log_path):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("first\nimport failed: boom\n")
        return subprocess.Popen([sys.executable, "-c", "raise SystemExit(7)"])

    monkeypatch.setattr(daemon, "_spawn", spawn)
    assert daemon.start(wait_s=10) == 1
    err = capsys.readouterr().err
    assert "exited with status 7" in err and "import failed: boom" in err


def test_start_times_out_with_the_log_tail(rig, monkeypatch, capsys):
    from arke import daemon

    def spawn(log_path):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("still loading\n")
        return subprocess.Popen(["sleep", "30"])

    procs = []
    monkeypatch.setattr(daemon, "_spawn", lambda p: procs.append(spawn(p)) or procs[-1])
    try:
        assert daemon.start(wait_s=1) == 1
        err = capsys.readouterr().err
        assert "did not answer" in err and "still loading" in err
    finally:
        procs[0].kill()
        procs[0].wait()


def test_start_status_second_start_restart_stop(rig):
    port, state, env = rig
    pid_file = state / "run" / "arke.pid"
    assert _arke(env, "status").returncode == 3
    out = _arke(env, "daemon", "status", "--json")
    assert out.returncode == 3 and json.loads(out.stdout)["running"] is False
    try:
        out = _arke(env, "daemon", "start")
        assert out.returncode == 0, out.stderr
        pid = int(pid_file.read_text())
        assert f"pid {pid}" in out.stdout

        out = _arke(env, "daemon", "status", "--json")
        assert out.returncode == 0
        health = json.loads(out.stdout)
        assert health["ok"] is True and health["service"] == "arke"
        out = _arke(env, "status")
        assert out.returncode == 0 and "running" in out.stdout and str(port) in out.stdout

        again = _arke(env, "daemon", "start")
        assert again.returncode == 1 and f"already running (pid {pid})" in again.stderr
        run_again = _arke(env, "start")
        assert run_again.returncode == 1 and "already running" in run_again.stderr
        assert int(pid_file.read_text()) == pid

        out = _arke(env, "daemon", "restart")
        assert out.returncode == 0, out.stderr
        new_pid = int(pid_file.read_text())
        assert new_pid != pid

        log = (state / "logs" / "arke.log").read_text()
        assert log.count("=== arke") == 2 and f"pid {new_pid}" in log
    finally:
        out = _arke(env, "stop", "--timeout", "20")
    assert out.returncode == 0 and "exited after" in out.stdout
    assert not pid_file.exists()
    assert _arke(env, "daemon", "status").returncode == 3
    assert _arke(env, "daemon", "stop").stdout.strip() == "arke: not running"


def test_fleet_report_reads_the_rotated_log_then_the_current_one(rig, tmp_path):
    port, state, env = rig
    (state / "logs").mkdir(parents=True)
    (state / "logs" / "arke.log.1").write_text("old line\n")
    (state / "logs" / "arke.log").write_text("new line\n")
    text = (REPO / "scripts" / "fleet_report.py").read_text()
    head = text[:text.index("_spec = ")]            # the imports and log_lines(), no network
    probe = tmp_path / "probe.py"
    probe.write_text(head + "\nprint(list(log_lines()))\n")
    out = subprocess.run([sys.executable, str(probe)], env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "['old line\\n', 'new line\\n']"
