"""arke.paths — where Arke keeps things, following the Subtexture layout.

    config   $SUBTEXTURE_CONFIG_DIR, else $XDG_CONFIG_HOME/subtexture, else
             ~/.config/subtexture
    state    $SUBTEXTURE_STATE_DIR, else $XDG_STATE_HOME/subtexture, else
             ~/.local/state/subtexture

An empty variable counts as unset. Nothing here creates a directory.
"""
from __future__ import annotations

import os
from pathlib import Path

APP = "arke"


def _env(name: str) -> Path | None:
    v = os.environ.get(name)
    return Path(v).expanduser() if v else None


def home() -> Path:
    return Path(os.environ.get("HOME") or os.environ.get("USERPROFILE") or Path.home())


def subtexture_config_dir() -> Path:
    return _env("SUBTEXTURE_CONFIG_DIR") \
        or (_env("XDG_CONFIG_HOME") or home() / ".config") / "subtexture"


def subtexture_state_dir() -> Path:
    return _env("SUBTEXTURE_STATE_DIR") \
        or (_env("XDG_STATE_HOME") or home() / ".local" / "state") / "subtexture"


def global_config_file() -> Path:
    """The stack-wide file holding `auth_mode` and `[ports]`."""
    return subtexture_config_dir() / "config.toml"


def app_state_dir() -> Path:
    """Arke's own mutable state: the active-server choice."""
    return subtexture_state_dir() / APP


def active_file() -> Path:
    return app_state_dir() / "active.json"
