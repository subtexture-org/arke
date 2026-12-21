"""arke.configcheck — what the config in effect is, where it comes from, and whether
anything in it is wrong.

    arke config show [--json]     the values in effect and which file set them
    arke config check [--json]    problems, one per line; exit 1 when any is an error

Both read files only. Neither needs Arke to be running, and neither changes
anything.

A problem is an `error` when Arke cannot do what the file asks (an address that is
not a URL, a machine with no way to reach it) and a `warning` when the file probably
does not say what its author meant (a top-level key Arke does not read, a credential
file that is not there).
"""
from __future__ import annotations

import json

from . import config, credentials, machines, paths, relay

_TOP_LEVEL = {"active", "tailscale_bin", "server", "render_servers", "render_pool",
              "render_server_auth_files", "render_server_header_files",
              "render_server_headers", "render_server_limits", "timeouts", "health",
              "render_discovery", "fleet_sampler", "gen", "machines", "rented_groups"}


def _flat(node: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in node.items():
        key = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict) and v:
            out |= _flat(v, key)
        else:
            out[key] = v
    return out


def _own() -> dict:
    src = config.source()
    return config._read(src) if src else {}


def show() -> dict:
    """{"files": where each layer is, "values": every key in effect, "setBy": the
    keys set outside the packaged defaults, "chosen": what a control last chose}."""
    own = _own()
    set_by = {k: "own file" for k in _flat(own)}
    stack = paths.global_config_file()
    values = _flat(config.load())
    if "port" not in (own.get("server") or {}):
        values["server.port"] = config.port()
        if stack.is_file() and config.port() != config.DEFAULT_PORT:
            set_by["server.port"] = "stack file"
    chosen = {}
    if relay.active_source()[0] == "control":
        chosen["render.active"] = relay.active_name()
    for name in machines.spec():
        use, _ = machines.stored(name)
        if use:
            chosen[f"machine.{name}.use"] = use
    return {"files": {"default": str(config._DEFAULT_PATH),
                      "own": str(config.source()) if config.source() else None,
                      "stack": str(stack) if stack.is_file() else None,
                      "chosen": str(paths.app_state_dir())},
            "values": values, "setBy": dict(sorted(set_by.items())), "chosen": chosen}


def _is_url(v) -> bool:
    return isinstance(v, str) and v.startswith(("http://", "https://")) and len(v) > 8


def check() -> list[dict]:
    """Every problem found, errors first. An empty list means none."""
    found: list[dict] = []

    def add(level: str, key: str, text: str) -> None:
        found.append({"level": level, "key": key, "text": text})

    try:
        cfg = config.load(force=True)
    except Exception as e:                            # noqa: BLE001 — the file does not parse
        return [{"level": "error", "key": "", "text": "the config file cannot be read: "
                                                       f"{type(e).__name__}: {str(e)[:200]}"}]
    for key in cfg:
        if key not in _TOP_LEVEL:
            add("warning", key, "is not a key Arke reads; check the spelling")
    servers = cfg.get("render_servers") or {}
    for name, url in servers.items():
        if not _is_url(url):
            add("error", f"render_servers.{name}", f"should be an http or https URL; it is {url!r}")
    port = (cfg.get("server") or {}).get("port")
    if port is not None and not (isinstance(port, int) and not isinstance(port, bool)):
        add("error", "server.port", f"should be a whole number; it is {port!r}")
    active = str(cfg.get("active") or "")
    if active and active not in servers:
        if cfg.get("render_discovery"):
            add("warning", "active", f"names {active!r}, which is not in render_servers; it "
                                     "works only while discovery finds a server of that name")
        else:
            add("error", "active", f"names {active!r}, which is not in render_servers")
    for name, file in (cfg.get("render_server_auth_files") or {}).items():
        if credentials.read_secret(file) is None:
            add("warning", f"render_server_auth_files.{name}",
                f"no credential at {credentials.resolve(file)}")
    for name in machines.spec():
        why = machines.problem(name)
        if why:
            add("error", f"machines.{name}", why.replace(f"machines.{name}", "").strip(". ")
                or why)
        for use, row in machines.uses(name).items():
            target = row.get("render_server")
            if target and target not in servers:
                add("error", f"machines.{name}.uses.{use}.render_server",
                    f"names {target!r}, which is not in render_servers")
    kinds = (cfg.get("gen") or {}).get("kinds") or {}
    for kind, k in kinds.items():
        for name, s in ((k or {}).get("servers") or {}).items():
            key = f"gen.kinds.{kind}.servers.{name}"
            if not isinstance(s, dict) or not (s.get("url") or s.get("tailscale")):
                add("error", key, "has neither url nor tailscale, so it names no server")
                continue
            if s.get("url") and not _is_url(s["url"]):
                add("error", f"{key}.url", f"should be an http or https URL; it is {s['url']!r}")
            when = s.get("when")
            if isinstance(when, dict):
                m, u = str(when.get("machine")), str(when.get("use"))
                if m not in machines.spec():
                    add("error", f"{key}.when", f"names the machine {m!r}, which is not in machines")
                elif u not in machines.uses(m):
                    add("error", f"{key}.when", f"names the use {u!r}, which machines.{m} lacks")
    rented = cfg.get("rented_groups") or {}
    if rented:
        missing = [k for k in ("org", "project", "api_key_file") if not rented.get(k)]
        if missing:
            add("error", "rented_groups", f"lacks {', '.join(missing)}")
        elif credentials.read_secret(rented["api_key_file"]) is None:
            add("warning", "rented_groups.api_key_file",
                f"no key at {credentials.resolve(rented['api_key_file'])}")
    return sorted(found, key=lambda p: (p["level"] != "error", p["key"]))


# ── the commands ─────────────────────────────────────────────────────────────────

def show_command(as_json: bool) -> int:
    doc = show()
    if as_json:
        print(json.dumps(doc, indent=2, default=str))
        return 0
    for name, path in doc["files"].items():
        print(f"{name + ':':<9} {path or '(none)'}")
    print()
    width = max(len(k) for k in doc["values"])
    for key, value in sorted(doc["values"].items()):
        by = doc["setBy"].get(key, "")
        print(f"{key:<{width}}  {json.dumps(value, default=str):<44} {by}".rstrip())
    if doc["chosen"]:
        print("\nchosen with a control:")
        for key, value in doc["chosen"].items():
            print(f"  {key} = {value}")
    return 0


def check_command(as_json: bool) -> int:
    problems = check()
    errors = sum(p["level"] == "error" for p in problems)
    where = config.source() or "the packaged defaults"
    if as_json:
        print(json.dumps({"ok": not errors, "problems": problems}, indent=2))
    elif not problems:
        print(f"arke: the config is fine ({where})")
    else:
        for p in problems:
            print(f"{p['level'] + ':':<9} {(p['key'] + ' ' if p['key'] else '')}{p['text']}")
        print(f"arke: {errors} error(s), {len(problems) - errors} warning(s) in {where}")
    return 1 if errors else 0
