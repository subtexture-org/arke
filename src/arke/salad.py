"""arke.salad — the one client for SaladCloud's public API.

Used by discovery (which container group a machine is in), the fleet sampler (which
machines are up), the rented-group controls (state, price, start and stop) and
scripts/fleet_report.py (prices). Organization, project and the
API key file always come from the user's config; nothing here has a default for them.
"""
from __future__ import annotations

import json
import urllib.request

from .credentials import read_secret, resolve

API = "https://api.salad.com/api/public"
# The API refuses urllib's default User-Agent.
USER_AGENT = "arke"
_TIMEOUT_S = 20.0


def read_key(path) -> str:
    """The API key in the file at `path`. Raises when there is none."""
    key = read_secret(path)
    if not key:
        raise RuntimeError(f"no Salad API key at {resolve(path) if path else path}")
    return key


def get(org: str, path: str, key: str) -> dict:
    """GET {API}/organizations/{org}/{path}, parsed."""
    req = urllib.request.Request(f"{API}/organizations/{org}/{path}",
                                 headers={"Salad-Api-Key": key, "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as r:
        return json.loads(r.read())


def post(org: str, path: str, key: str) -> None:
    """POST {API}/organizations/{org}/{path} with no body. Raises on a refusal."""
    req = urllib.request.Request(f"{API}/organizations/{org}/{path}", data=b"", method="POST",
                                 headers={"Salad-Api-Key": key, "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as r:
        r.read()


def groups(org: str, project: str, key: str) -> list[dict]:
    """Every container group in the project."""
    return get(org, f"projects/{project}/containers", key).get("items") or []


def instances(org: str, project: str, group: str, key: str) -> list[dict]:
    """The instances of one container group."""
    return get(org, f"projects/{project}/containers/{group}/instances", key).get("instances") or []


def gpu_classes(org: str, key: str) -> list[dict]:
    return get(org, "gpu-classes", key).get("items") or []
