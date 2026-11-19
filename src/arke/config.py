"""arke.config — packaged defaults + deep-merged override.

Resolution order for the override file (first hit wins):
    $ARKE_CONFIG  →  ./arke.yml  →  ~/.config/arke/arke.yml

The override is DEEP-MERGED over the packaged arke.default.yml: a partial override
only replaces the keys it names (dicts merge recursively; scalars/lists replace).
This is the shadow-footgun fix carried over from Iris — a two-line override file
must never silently erase the rest of the defaults.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

_DEFAULT_PATH = Path(__file__).parent / "arke.default.yml"
_USER_PATH = Path.home() / ".config" / "arke" / "arke.yml"

_cache: dict | None = None


def state_dir() -> Path:
    """Where Arke writes its log and the fleet samples: $XDG_STATE_HOME/arke, which
    is ~/.local/state/arke unless the variable is set (goodlux, 2026-11-19: the
    squad's apps follow the XDG layout; config stays in ~/.config/arke)."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "arke"


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def override_path() -> Path:
    """The override file Arke reads — and the one persist() writes back to."""
    env = os.environ.get("ARKE_CONFIG")
    if env:
        return Path(env)
    local = Path("arke.yml")
    if local.exists():
        return local
    return _USER_PATH


def load(*, force: bool = False) -> dict:
    global _cache
    if _cache is not None and not force:
        return _cache
    with open(_DEFAULT_PATH) as f:
        cfg = yaml.safe_load(f) or {}
    ovr = override_path()
    if ovr.exists():
        with open(ovr) as f:
            cfg = _deep_merge(cfg, yaml.safe_load(f) or {})
    _cache = cfg
    return cfg


def get(*keys, default=None) -> Any:
    node = load()
    for k in keys:
        if not isinstance(node, dict) or k not in node:
            return default
        node = node[k]
    return node


def persist(key: str, value) -> None:
    """Write ONE top-level key into the override file (creating it if absent) and
    refresh the cache. Used by the /servers/active switch so the chosen render
    server survives a restart. Touches only that key — the rest of the user's
    override file is preserved verbatim (as parsed YAML)."""
    ovr = override_path()
    existing: dict = {}
    if ovr.exists():
        with open(ovr) as f:
            existing = yaml.safe_load(f) or {}
    existing[key] = value
    ovr.parent.mkdir(parents=True, exist_ok=True)
    with open(ovr, "w") as f:
        yaml.safe_dump(existing, f, default_flow_style=False, sort_keys=False)
    load(force=True)
