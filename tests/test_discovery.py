"""arke.discovery — proven on a canned `tailscale status --json`, no daemon needed."""
import base64

STATUS = {
    "Self": {"HostName": "robs-mac", "TailscaleIPs": ["100.64.0.1"]},
    "Peer": {
        "nodekey:aaa": {"HostName": "forge-abc123", "DNSName": "forge-abc123.tail.ts.net.",
                        "TailscaleIPs": ["100.64.0.10", "fd7a::10"], "Online": True,
                        "Tags": ["tag:forge"]},
        "nodekey:bbb": {"HostName": "forge-def456", "DNSName": "forge-def456.tail.ts.net.",
                        "TailscaleIPs": ["100.64.0.11"], "Online": False,
                        "Tags": ["tag:forge"]},
        "nodekey:ccc": {"HostName": "forge-lap789", "TailscaleIPs": ["100.64.0.12"],
                        "Online": True, "Tags": ["tag:forge", "tag:forge-laptop"]},
        "nodekey:ddd": {"HostName": "printer", "TailscaleIPs": ["100.64.0.50"],
                        "Online": True, "Tags": []},
        "nodekey:eee": {"HostName": "v6only", "TailscaleIPs": ["fd7a::99"],
                        "Online": True, "Tags": ["tag:forge"]},
    },
}


def test_parse_peers_keeps_only_tagged_v4_peers():
    from arke import discovery
    peers = discovery.parse_peers(STATUS, tag="tag:forge", port=8000)
    assert set(peers) == {"forge-abc123", "forge-def456", "forge-lap789"}
    assert peers["forge-abc123"]["url"] == "http://100.64.0.10:8000"
    assert peers["forge-abc123"]["online"] is True
    assert peers["forge-def456"]["online"] is False
    assert "printer" not in peers and "v6only" not in peers


def test_servers_are_ready_online_peers_only(monkeypatch):
    from arke import discovery
    import time
    peers = discovery.parse_peers(STATUS, tag="tag:forge", port=8000)
    peers["forge-abc123"]["ready"] = True          # healthz answered
    peers["forge-lap789"]["ready"] = False         # still loading its model
    monkeypatch.setattr(discovery, "_peers", peers)
    monkeypatch.setattr(discovery, "_peers_at", time.time())
    assert discovery.servers() == {"forge-abc123": "http://100.64.0.10:8000"}
    # a stale reading is no reading
    monkeypatch.setattr(discovery, "_peers_at", time.time() - 10_000)
    assert discovery.servers() == {}


def test_headers_build_basic_auth_from_api_auth(monkeypatch):
    from arke import discovery
    monkeypatch.setattr(discovery, "spec",
                        lambda: {"api_auth": "forge:s3cret", "headers": {"X-Test": "1"}})
    h = discovery.headers()
    assert h["X-Test"] == "1"
    assert h["Authorization"] == "Basic " + base64.b64encode(b"forge:s3cret").decode()


def test_max_batch_by_tag_beats_flat_cap(monkeypatch):
    from arke import discovery
    import time
    peers = discovery.parse_peers(STATUS, tag="tag:forge", port=8000)
    monkeypatch.setattr(discovery, "_peers", peers)
    monkeypatch.setattr(discovery, "_peers_at", time.time())
    monkeypatch.setattr(discovery, "spec",
                        lambda: {"max_batch": 3, "max_batch_by_tag": {"tag:forge-laptop": 2}})
    assert discovery.max_batch_for("forge-lap789") == 2
    assert discovery.max_batch_for("forge-abc123") == 3
    assert discovery.max_batch_for("not-a-peer") == 3


def test_relay_merges_discovered_after_static(monkeypatch):
    from arke import discovery, relay, config
    import time
    peers = discovery.parse_peers(STATUS, tag="tag:forge", port=8000)
    peers["forge-abc123"]["ready"] = True
    monkeypatch.setattr(discovery, "_peers", peers)
    monkeypatch.setattr(discovery, "_peers_at", time.time())
    monkeypatch.setattr(discovery, "spec", lambda: {"pool": True, "api_auth": "forge:x"})
    cfg = {"render_servers": {"clxbox": "http://clxbox.local:7860"},
           "render_pool": {"enabled": ["clxbox"]}, "active": "clxbox"}

    def fake_get(*keys, default=None):
        node = cfg
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node
    monkeypatch.setattr(config, "get", fake_get)

    assert relay.servers() == {"clxbox": "http://clxbox.local:7860",
                               "forge-abc123": "http://100.64.0.10:8000"}
    assert relay.pool_names() == ["clxbox", "forge-abc123"]     # static first
    assert relay.server_headers("clxbox") == {}
    assert relay.server_headers("forge-abc123")["Authorization"].startswith("Basic ")
    assert relay.door_members("forge-abc123") == ["forge-abc123"]   # its own door
