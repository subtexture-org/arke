"""arke.credentials — the one place a credential is read or turned into a header.

Every credential is the path of a file that holds it. A relative name is looked up
in the Subtexture secrets folder (<config>/secrets, normally
~/.config/subtexture/secrets); an absolute or ~ path is used as written. A secret
file that group or others can read draws one warning.

A credential written inline in the config file still works, and draws one warning
that names the key and the secrets folder. No value is ever logged.
"""
from __future__ import annotations

import base64
import os
import re
import stat
import sys
from pathlib import Path

from . import paths

_warned: set[str] = set()
_SENSITIVE_HEADER = re.compile(r"authorization|cookie|key|token|secret|password", re.I)


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        print(f"arke: WARNING, {message}", file=sys.stderr)


def resolve(path) -> Path:
    """Where a named secret file is: relative names live in the secrets folder."""
    p = Path(str(path)).expanduser()
    return p if p.is_absolute() else paths.secrets_dir() / p


def read_secret(path) -> str | None:
    """The stripped text of the secret file `path`, or None when there is no path,
    the file is missing or unreadable, or it is empty. Never raises: the caller
    decides what a missing credential means."""
    if not path:
        return None
    p = resolve(path)
    try:
        if os.name == "posix" and stat.S_IMODE(p.stat().st_mode) & 0o077:
            _warn_once(f"secret file {p} is readable by group or others; run chmod 600 on it")
        with open(p) as f:
            return f.read().strip() or None
    except OSError:
        return None


def basic_auth(cred: str | None) -> dict[str, str]:
    """`user:password` as an HTTP Basic Authorization header; {} for no credential."""
    if not cred:
        return {}
    return {"Authorization": "Basic " + base64.b64encode(str(cred).encode()).decode("ascii")}


def inline(key: str, value, *, file_key: str | None = None):
    """Pass an inline credential through, warning once that it belongs in a file.
    `key` is the config key as the user wrote it; the value is not logged."""
    if value:
        _warn_once(f"config key {key} holds a credential inline; put it in a file under "
                   f"{paths.secrets_dir()} and name that file with {file_key or key + '_file'}")
    return value


def headers(prefix: str, inline_headers, header_files, *, files_key: str) -> dict[str, str]:
    """Request headers from a table of literal values and a table of secret files.
    A literal header whose name looks like a credential draws the inline warning; a
    header file that cannot be read is skipped with one warning."""
    out: dict[str, str] = {}
    for name, value in (inline_headers or {}).items():
        if _SENSITIVE_HEADER.search(str(name)):
            inline(f"{prefix}.{name}", value, file_key=f"{files_key}.{name}")
        out[str(name)] = str(value)
    for name, path in (header_files or {}).items():
        value = read_secret(path)
        if value is None:
            _warn_once(f"no credential at {resolve(path)} (named by {files_key}.{name})")
            continue
        out[str(name)] = value
    return out
