"""arke.fleet_sampler — every few minutes, one CSV row per Salad instance per group.

The only record of "machine-hours in state X per group": Salad's public API reports
what is running now and nothing about the past. Rows are appended to
<state dir>/fleet-samples.csv (ts,group,machine_id,state,ready,pulling), which
scripts/fleet_report.py turns into cost per image.

A background thread inside Arke: `arke start` starts it and `arke stop` ends it with
the process (goodlux, 2026-11-19; until then it was a loose script somebody had to
remember to start, and it had not run since 2026-09-23). Off unless arke.yml has

    fleet_sampler:
      enabled: true
      org: <salad organization>
      project: <salad project>
      api_key_file: ~/.config/arke/salad-api-key
      interval_seconds: 300

Nothing restarts it. A round that fails writes an `error:<Type>` row, so a broken
key shows in the data; a gap in the timestamps means Arke was down.
"""
from __future__ import annotations

import csv
import json
import os
import sys
import threading
import time
import urllib.request

from . import config

_thread: threading.Thread | None = None
_guard = threading.Lock()
_HEADER = ["ts", "group", "machine_id", "state", "ready", "pulling"]


def spec() -> dict | None:
    s = config.get("fleet_sampler", default=None)
    return s if isinstance(s, dict) and s.get("enabled") else None


def samples_path():
    return config.state_dir() / "fleet-samples.csv"


def _get(url: str, key: str) -> dict:
    req = urllib.request.Request(url, headers={"Salad-Api-Key": key,
                                               "User-Agent": "arke-fleet-sampler"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def sample(s: dict) -> list[list]:
    """One round: every group in the project, read from Salad each time, so a new
    group is sampled from its first minute."""
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    key = open(os.path.expanduser(str(s["api_key_file"]))).read().strip()
    base = (f"https://api.salad.com/api/public/organizations/{s['org']}"
            f"/projects/{s['project']}/containers")
    try:
        groups = [g["name"] for g in _get(base, key).get("items", [])]
    except Exception as e:                            # noqa: BLE001
        return [[ts, "", "", f"error:{type(e).__name__}", 0, ""]]
    rows: list[list] = []
    for g in groups:
        try:
            instances = _get(f"{base}/{g}/instances", key).get("instances") or []
        except Exception as e:                        # noqa: BLE001
            rows.append([ts, g, "", f"error:{type(e).__name__}", 0, ""])
            continue
        for i in instances:
            rows.append([ts, g, i.get("machine_id", ""), i.get("state", ""),
                         int(bool(i.get("ready"))), i.get("pulling_progress", "")])
        if not instances:
            rows.append([ts, g, "", "none", 0, ""])
    return rows


def _loop(s: dict) -> None:
    out = samples_path()
    out.parent.mkdir(parents=True, exist_ok=True)
    interval = float(s["interval_seconds"])
    while True:
        try:
            rows = sample(s)
            new = not out.exists()
            with open(out, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(_HEADER)
                w.writerows(rows)
        except Exception as e:                        # noqa: BLE001
            print(f"arke-fleet-sampler FAILED {type(e).__name__}: {str(e)[:160]}",
                  file=sys.stderr)
        time.sleep(interval)


def start() -> None:
    global _thread
    s = spec()
    if s is None:
        return
    missing = [k for k in ("org", "project", "api_key_file", "interval_seconds") if not s.get(k)]
    if missing:
        print(f"arke-fleet-sampler NOT started: fleet_sampler is missing {missing}",
              file=sys.stderr)
        return
    with _guard:
        if _thread is None:
            _thread = threading.Thread(target=_loop, args=(s,), name="arke-fleet-sampler",
                                       daemon=True)
            _thread.start()
            print(f"arke-fleet-sampler: every {s['interval_seconds']} s → {samples_path()}",
                  file=sys.stderr)
