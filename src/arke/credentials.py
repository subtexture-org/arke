"""arke.credentials — the one place a credential is read from a file or turned into
a header."""
from __future__ import annotations

import base64
import os


def read_secret(path) -> str | None:
    """The stripped text of the file at `path`, or None when there is no path, the
    file is missing or unreadable, or it is empty. Never raises: the caller decides
    what a missing credential means."""
    if not path:
        return None
    try:
        with open(os.path.expanduser(str(path))) as f:
            return f.read().strip() or None
    except OSError:
        return None


def basic_auth(cred: str | None) -> dict[str, str]:
    """`user:password` as an HTTP Basic Authorization header; {} for no credential."""
    if not cred:
        return {}
    return {"Authorization": "Basic " + base64.b64encode(str(cred).encode()).decode("ascii")}
