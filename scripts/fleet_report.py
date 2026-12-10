#!/usr/bin/env python3
"""Cost per image per Salad group, from two sources and nothing else:
  <state>/subtexture/arke/fleet-samples.csv   (5-min samples: which machine was in which group, in what state)
  <state>/subtexture/logs/arke.log[.1]        (arke-req lines: node, status, seconds, images=N px=WxH)
<state> is $XDG_STATE_HOME or ~/.local/state.

    scripts/fleet_report.py [--since 2026-09-07T00:00:00Z] [--until ...]

Per group: machine-hours running, machine-hours pulling/creating, dollars (running
hours x the group's price), requests, images, images per running hour, dollars per
image. Prices come from Salad's gpu-classes API for the group's priority; a group
mixing 3090 and 3090 Ti is charged at the midpoint (<=5% error either way).
A request line without images= (logged before 2026-09-07) counts its images from the
nearest preceding arke-reshape line for the same node, else as 1."""
import csv, re, sys, time
from collections import defaultdict

from arke import config, paths, salad

SAMPLES = str(paths.samples_file())


def log_lines():
    """Every line of Arke's log, oldest first: the rotated file, then the current one."""
    for path in (paths.rotated_log_file(), paths.log_file()):
        if path.exists():
            with open(path, errors="replace") as f:
                yield from f


# Organization, project and key file are the fleet sampler's, from Arke's config.
_spec = config.get("fleet_sampler", default=None) or {}
_missing = [k for k in ("org", "project", "api_key_file") if not _spec.get(k)]
if _missing:
    sys.exit(f"fleet_report: fleet_sampler is missing {_missing} in {config.config_file()}")
ORG, PROJECT = str(_spec["org"]), str(_spec["project"])
KEY = salad.read_key(_spec["api_key_file"])
SAMPLE_H = 5 / 60.0

def arg(name, default=None):
    if name in sys.argv:
        return sys.argv[sys.argv.index(name) + 1]
    return default

since = arg("--since", time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime()))
until = arg("--until", "9999")

# price per running hour per group = mean over its gpu classes at its priority
classes = {g["id"]: g for g in salad.gpu_classes(ORG, KEY)}
price = {}
for g in salad.groups(ORG, PROJECT, KEY):
    pri = g.get("priority") or g["container"].get("priority") or "low"
    ps = []
    for cid in g["container"]["resources"].get("gpu_classes") or []:
        for p in classes.get(cid, {}).get("prices", []):
            if p["priority"] == pri:
                ps.append(float(p["price"]))
    price[g["name"]] = (sum(ps) / len(ps) if ps else 0.0, pri)

# samples → machine→group, hours by state
hours = defaultdict(lambda: defaultdict(float))
machine_group = {}
first_ts = last_ts = None
with open(SAMPLES) as f:
    for r in csv.DictReader(f):
        if not (since <= r["ts"] < until):
            continue
        first_ts = first_ts or r["ts"]; last_ts = r["ts"]
        if r["machine_id"]:
            machine_group[r["machine_id"][:8]] = r["group"]
            st = "running" if r["state"] == "running" and r["ready"] == "1" else "pulling"
            hours[r["group"]][st] += SAMPLE_H

# arke.log → requests, seconds, images per node
req_re = re.compile(r"^arke-req (\S+) POST sdapi/v1/(txt2img|img2img) \[forge-([0-9a-f]{8})[^\]]*\] (HTTP\d+|\S+) ([\d.]+)s(?: images=(\d+) px=(\d+)x(\d+))?")
reshape_re = re.compile(r"^arke-reshape (\d+) images .* on forge-([0-9a-f]{8})")
last_reshape = {}
stats = defaultdict(lambda: {"requests": 0, "ok": 0, "seconds": 0.0, "images": 0})
for line in log_lines():
    m = reshape_re.match(line)
    if m:
        last_reshape[m.group(2)] = int(m.group(1)); continue
    m = req_re.match(line)
    if not m:
        continue
    ts, _, mid, outcome, secs, imgs, w, h = m.groups()
    if not (since <= ts < until):
        continue
    g = machine_group.get(mid)
    if g is None:
        continue                                   # a machine the samples never saw
    n = int(imgs) if imgs else last_reshape.pop(mid, 1)
    s = stats[g]; s["requests"] += 1; s["seconds"] += float(secs)
    if outcome == "HTTP200":
        s["ok"] += 1; s["images"] += n

print(f"window {first_ts} .. {last_ts} (UTC)")
print(f"{'group':18} {'pri':6} {'$/h':>6} {'run h':>7} {'pull h':>7} {'pull%':>6} {'$':>7} {'reqs':>5} {'imgs':>6} {'img/run-h':>9} {'$/img':>7}")
for g in sorted(set(hours) | set(stats)):
    p, pri = price.get(g, (0.0, "?"))
    run, pull = hours[g]["running"], hours[g]["pulling"]
    dollars = run * p
    st = stats[g]
    pullpct = 100 * pull / (run + pull) if run + pull else 0
    ipr = st["images"] / run if run else 0
    dpi = dollars / st["images"] if st["images"] else 0
    print(f"{g:18} {pri:6} {p:6.3f} {run:7.2f} {pull:7.2f} {pullpct:5.0f}% {dollars:7.2f} {st['requests']:5d} {st['images']:6d} {ipr:9.1f} {dpi:7.3f}")
print("run h = machine-hours in state running+ready; pull h = downloading/creating; $ = run h x $/h (Salad bills running time).")

# Per-machine speed: WALL seconds per image at 1536 (whole request, start to finish,
# divided by the images in it). Not forge's per-step readout — that only counts sampling;
# this catches the minutes a swapping host loses around it. Flagged over twice its class median.
per = defaultdict(list)
rx1 = re.compile(r"^arke-req (\S+) POST sdapi/v1/txt2img \[(\S+?)\] HTTP200 ([\d.]+)s images=(\d+) px=1536x1536")
for line in log_lines():
    m = rx1.match(line)
    if not m or not (since <= m.group(1) < until):
        continue
    n = int(m.group(4))
    if n in (1, 2, 4):
        per[m.group(2)[:14]].append(float(m.group(3)) / n)          # wall seconds per image
if per:
    # compare within a card class (group name up to the first '-v' suffix), never across
    def cls(mach):
        g = machine_group.get(mach.replace("forge-", "")[:8], mach)
        return g.split("-v")[0] if g.startswith("forge-") else g
    by_cls = defaultdict(list)
    for mach, vs in per.items():
        by_cls[cls(mach)].extend(vs)
    cls_med = {c: sorted(v)[len(v) // 2] for c, v in by_cls.items()}
    print("\nper machine, wall seconds per image at 1536, whole request (flag = over twice its class median):")
    for mach, vs in sorted(per.items(), key=lambda kv: -sorted(kv[1])[len(kv[1]) // 2]):
        vs.sort(); med = vs[len(vs) // 2]; g = machine_group.get(mach.replace("forge-", "")[:8], "")
        flag = "  <-- SLOW HOST" if med > 2 * cls_med[cls(mach)] else ""
        print(f"  {mach:16} {g:18} n={len(vs):4d} median {med:6.0f}s  min {vs[0]:5.0f}s{flag}")
