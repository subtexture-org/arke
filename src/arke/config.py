"""arke.config — packaged defaults with the user's file laid over them.

The packaged arke.default.toml is always the base layer. The FIRST of these that
exists is deep-merged on top of it:
  1. $ARKE_CONFIG (an explicit path, .toml or .yml)
  2. ./arke.yml in the working directory
  3. $SUBTEXTURE_CONFIG_DIR/arke/config.toml
  4. ~/.config/subtexture/arke/config.toml   (the Subtexture install)
  5. ~/.config/arke/config.toml              (a standalone install)
  6. ~/.config/arke/arke.yml                 (the older YAML form, still read)
TOML and YAML carry the same keys in the same shape; a .toml file is read with
tomllib, anything else as YAML.

Deep merge: tables merge key by key, scalars and lists replace. The defaults name no
servers and no generation kinds, so the user's file is the whole list of each.

Arke never writes a config file. The one setting changed at run time, the active
render server, is kept in the state directory (see arke.relay).
"""
from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path
from typing import Any

from . import paths

DEFAULT_PORT = 1216
_DEFAULT_PATH = Path(__file__).parent / "arke.default.toml"

_cache: dict | None = None
_source: Path | None = None


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def candidates() -> list[Path]:
    """Every place a user config is looked for, in order."""
    out: list[Path] = []
    env = os.environ.get("ARKE_CONFIG")
    if env:
        out.append(Path(env).expanduser())
    out.append(Path.cwd() / "arke.yml")
    sub = os.environ.get("SUBTEXTURE_CONFIG_DIR")
    if sub:
        out.append(Path(sub).expanduser() / "arke" / "config.toml")
    cfg = paths.home() / ".config"
    out.append(cfg / "subtexture" / "arke" / "config.toml")
    out.append(cfg / "arke" / "config.toml")
    out.append(cfg / "arke" / "arke.yml")
    return out


def suggested_path() -> Path:
    """Where a new user config belongs: what an error message should name when no
    config file exists yet."""
    sub = os.environ.get("SUBTEXTURE_CONFIG_DIR")
    if sub:
        return Path(sub).expanduser() / "arke" / "config.toml"
    return paths.home() / ".config" / "subtexture" / "arke" / "config.toml"


def _read(p: Path) -> dict:
    if p.suffix == ".toml":
        return tomllib.loads(p.read_text())
    import yaml
    return yaml.safe_load(p.read_text()) or {}


def load(*, force: bool = False) -> dict:
    global _cache, _source
    if _cache is not None and not force:
        return _cache
    cfg = tomllib.loads(_DEFAULT_PATH.read_text())
    source = None
    env = os.environ.get("ARKE_CONFIG")
    if env and not Path(env).expanduser().is_file():
        print(f"arke: WARNING, $ARKE_CONFIG names {env}, which is not a file; "
              f"looking in the usual places", file=sys.stderr)
    for p in candidates():
        if p.is_file():
            over = _read(p)
            if not isinstance(over, dict):
                raise ValueError(f"{p}: the top level of a config file must be a table")
            cfg = _deep_merge(cfg, over)
            source = p
            break
    _cache, _source = cfg, source
    return cfg


def source() -> Path | None:
    """The user config file in use, or None when only the packaged defaults are."""
    load()
    return _source


def config_file() -> Path:
    """The file to name to a user: the one in use, else where to create one."""
    return source() or suggested_path()


def get(*keys, default=None) -> Any:
    node = load()
    for k in keys:
        if not isinstance(node, dict) or k not in node:
            return default
        node = node[k]
    return node


def port() -> int:
    """The port Arke listens on: `server.port` in Arke's config, else `[ports] arke`
    in the stack-wide config.toml, else 1216."""
    own = get("server", "port")
    if own is not None:
        return int(own)
    g = paths.global_config_file()
    try:
        shared = tomllib.loads(g.read_text()).get("ports", {}).get("arke")
        if shared is not None:
            return int(shared)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as e:
        print(f"arke: WARNING, cannot read [ports] from {g} ({type(e).__name__}: {e}); "
              f"using {DEFAULT_PORT}", file=sys.stderr)
    return DEFAULT_PORT


def state_dir() -> Path:
    """Where Arke writes its log and the fleet samples: $XDG_STATE_HOME/arke, which
    is ~/.local/state/arke unless the variable is set (goodlux, 2026-11-19: the
    squad's apps follow the XDG layout; config stays in ~/.config/arke)."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "arke"
