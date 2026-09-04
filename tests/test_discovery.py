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


def test_best_fit_tries_smallest_capable_backend_first(monkeypatch):
    from arke import discovery, relay, config
    import time
    peers = discovery.parse_peers({"Peer": {
        "a": {"HostName": "forge-5090", "TailscaleIPs": ["100.64.0.20"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-5090"]},
        "b": {"HostName": "forge-3090", "TailscaleIPs": ["100.64.0.21"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-3090"]},
        "c": {"HostName": "forge-4090", "TailscaleIPs": ["100.64.0.22"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-4090"]},
    }}, tag="tag:forge", port=8000)
    for p in peers.values():
        p["ready"] = True
    monkeypatch.setattr(discovery, "_peers", peers)
    monkeypatch.setattr(discovery, "_peers_at", time.time())
    monkeypatch.setattr(discovery, "spec", lambda: {
        "pool": True, "max_batch_by_tag": {"tag:forge-3090": 1, "tag:forge-4090": 3, "tag:forge-5090": 6}})
    cfg = {"render_servers": {}, "render_pool": {"enabled": []}, "active": "forge-5090"}

    def fake_get(*keys, default=None):
        node = cfg
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node
    monkeypatch.setattr(config, "get", fake_get)
    monkeypatch.setattr(relay, "_backend_locks", {})

    assert relay._dispatch_order() == ["forge-3090", "forge-4090", "forge-5090"]
    # a batch-1 job takes the 3090; the next batch-1 job, with the 3090 busy, takes the 4090
    assert relay.acquire_render_backend(images=1) == "forge-3090"
    assert relay.acquire_render_backend(images=1) == "forge-4090"
    # a batch-3 job skips the 3090 and the busy 4090 and lands on the 5090
    assert relay.acquire_render_backend(images=3) == "forge-5090"
    # everything busy → None (the 503 bounce)
    assert relay.acquire_render_backend(images=1) is None
    caps = relay.pool_by_cap()
    assert caps["1"]["busy"] == 1 and caps["6"]["busy"] == 1 and caps["3"]["busy"] == 1
    for n in ("forge-3090", "forge-4090", "forge-5090"):
        relay.release_render_backend(n)
    assert relay.pool_by_cap()["6"]["free"] == 1


def test_shape_for_picks_fewest_even_passes():
    from arke import relay
    assert relay.shape_for(6, 3) == (3, 2)
    assert relay.shape_for(6, 4) == (3, 2)
    assert relay.shape_for(6, 6) == (6, 1)
    assert relay.shape_for(5, 3) == (1, 5)      # prime: one at a time
    assert relay.shape_for(4, 1) == (1, 4)
    assert relay.shape_for(8, 3) == (2, 4)


def test_oversize_job_is_reshaped_onto_biggest_free_card(monkeypatch):
    from arke import discovery, relay, config
    import time
    peers = discovery.parse_peers({"Peer": {
        "b": {"HostName": "forge-3090", "TailscaleIPs": ["100.64.0.21"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-3090"]},
        "c": {"HostName": "forge-4090", "TailscaleIPs": ["100.64.0.22"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-4090"]},
    }}, tag="tag:forge", port=8000)
    for p in peers.values():
        p["ready"] = True
    monkeypatch.setattr(discovery, "_peers", peers)
    monkeypatch.setattr(discovery, "_peers_at", time.time())
    monkeypatch.setattr(discovery, "spec", lambda: {
        "pool": True, "max_batch_by_tag": {"tag:forge-3090": 1, "tag:forge-4090": 3}})
    cfg = {"render_servers": {}, "render_pool": {"enabled": []}, "active": "forge-4090"}
    monkeypatch.setattr(config, "get", lambda *k, default=None: (
        (lambda node: node)(cfg) if not k else __import__("functools").reduce(
            lambda n, key: n.get(key) if isinstance(n, dict) and key in n else None, k, cfg)) or default)
    monkeypatch.setattr(relay, "_backend_locks", {})
    assert relay.fits_anywhere(3) is True
    assert relay.fits_anywhere(6) is False        # no 5090 online
    assert relay.acquire_render_backend(images=6) is None
    assert relay.acquire_reshaped(6) == ("forge-4090", 3, 2)   # biggest free card, 2 passes
    assert relay.acquire_reshaped(6) == ("forge-3090", 1, 6)   # 4090 now busy → 3090, 6 passes
    assert relay.acquire_reshaped(6) is None                   # all busy → the busy bounce
    relay.release_render_backend("forge-4090"); relay.release_render_backend("forge-3090")


def test_reshape_when_exact_fit_card_is_busy(monkeypatch):
    """2026-09-03 hole: clxbox (cap 4) busy, a cap-3 node idle, a 4-image job →
    must come back reshaped (2×2) on the idle node, not 'busy'."""
    from arke import relay
    monkeypatch.setattr(relay, "pool_names", lambda: ["clxbox", "s3-1"])
    monkeypatch.setattr(relay, "servers", lambda: {"clxbox": "http://a", "s3-1": "http://b"})
    caps = {"clxbox": 4, "s3-1": 3}
    monkeypatch.setattr(relay, "server_max_batch", lambda n: caps[n])
    assert relay._lock_for("clxbox").acquire(blocking=False)      # clxbox mid-render
    try:
        assert relay.fits_anywhere(4) is True                      # a fitting card EXISTS
        assert relay.acquire_render_backend(images=4) is None      # ...but is not free
        found = relay.acquire_reshaped(4)
        assert found == ("s3-1", 2, 2)
        relay._lock_for("s3-1").release()
    finally:
        relay._lock_for("clxbox").release()


def test_reshape_honors_door_capacity(monkeypatch):
    """Five names, one gateway, capacity probe says 1 machine ready: reshape may hand
    out ONE of them, not two — stacking behind the gateway is the 125 s death."""
    from arke import relay
    names = ["s3-1", "s3-2"]
    monkeypatch.setattr(relay, "pool_names", lambda: names)
    monkeypatch.setattr(relay, "servers", lambda: {n: "http://g" for n in names})
    monkeypatch.setattr(relay, "server_max_batch", lambda n: 3)
    monkeypatch.setattr(relay, "door_capacity", lambda n: 1)
    monkeypatch.setattr(relay, "door_members", lambda n: names)
    first = relay.acquire_reshaped(4)
    try:
        assert first is not None and first[0] in names
        assert relay.acquire_reshaped(4) is None       # the one real machine is taken
    finally:
        relay._lock_for(first[0]).release()


def test_recreated_container_wins_over_its_ghost():
    """Same HostName twice: the stale offline entry (listed LAST) must not shadow
    the live one. The 2026-09-04 case: Arke rendered into 100.101.173.68 for 20 min."""
    from arke.discovery import parse_peers
    status = {"Peer": {
        "a": {"HostName": "forge-x", "DNSName": "forge-x-1.ts.net.", "Online": True,
              "TailscaleIPs": ["100.95.188.108"], "Tags": ["tag:forge"],
              "LastHandshake": "2026-09-03T18:47:24-07:00"},
        "b": {"HostName": "forge-x", "DNSName": "forge-x.ts.net.", "Online": False,
              "TailscaleIPs": ["100.101.173.68"], "Tags": ["tag:forge"],
              "LastHandshake": "0001-01-01T00:00:00Z"},
    }}
    got = parse_peers(status, tag="tag:forge", port=8000)
    assert list(got) == ["forge-x"]
    assert got["forge-x"]["url"] == "http://100.95.188.108:8000" and got["forge-x"]["online"]
    assert "_hs" not in got["forge-x"]
    # reversed order gives the same answer
    status["Peer"] = dict(reversed(list(status["Peer"].items())))
    assert parse_peers(status, tag="tag:forge", port=8000)["forge-x"]["url"] == "http://100.95.188.108:8000"


def test_fastest_order_puts_the_ranked_fast_cards_first(monkeypatch):
    """render_pool.order: fastest — the 5090s take every job they fit, the local box
    next, the 3090s soak up overflow; an unranked node goes last. Rob, 2026-09-04:
    with every flight at batch 4, best-fit left the 5090s answering only health polls."""
    from arke import discovery, relay, config
    import time
    peers = discovery.parse_peers({"Peer": {
        "a": {"HostName": "forge-3090", "TailscaleIPs": ["100.64.0.21"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-3090"]},
        "b": {"HostName": "forge-5090", "TailscaleIPs": ["100.64.0.20"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-5090"]},
        "c": {"HostName": "forge-mystery", "TailscaleIPs": ["100.64.0.22"], "Online": True,
              "Tags": ["tag:forge"]},
    }}, tag="tag:forge", port=8000)
    for p in peers.values():
        p["ready"] = True
    monkeypatch.setattr(discovery, "_peers", peers)
    monkeypatch.setattr(discovery, "_peers_at", time.time())
    monkeypatch.setattr(discovery, "spec", lambda: {
        "pool": True, "max_batch_by_tag": {"tag:forge-3090": 4, "tag:forge-5090": 6}})
    cfg = {"render_servers": {"clxbox": "http://clxbox.local:7860"},
           "render_server_limits": {"clxbox": {"max_batch": 4}},
           "render_pool": {"enabled": ["clxbox"], "order": "fastest",
                           "speed_rank": {"tag:forge-5090": 1, "clxbox": 2, "tag:forge-3090": 3}},
           "active": "clxbox"}

    def fake_get(*keys, default=None):
        node = cfg
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node
    monkeypatch.setattr(config, "get", fake_get)
    monkeypatch.setattr(relay, "_backend_locks", {})

    assert relay._dispatch_order() == ["forge-5090", "clxbox", "forge-3090", "forge-mystery"]
    # a batch-4 job lands on the 5090 first; the next, with the 5090 busy, on the local box
    assert relay.acquire_render_backend(images=4) == "forge-5090"
    assert relay.acquire_render_backend(images=4) == "clxbox"
    # best_fit is still there when asked for by name
    cfg["render_pool"]["order"] = "best_fit"
    monkeypatch.setattr(relay, "_backend_locks", {})
    order = relay._dispatch_order()
    assert order.index("forge-5090") > order.index("forge-3090")   # the uncapped mystery node is last


def test_one_missed_probe_keeps_a_ready_node_two_drop_it(monkeypatch):
    """Discovery strikes (2026-09-04): a busy node that answers /healthz late is not
    gone. One miss keeps it ready (and says so); the second in a row takes it out;
    a hit resets the count. A node that was never ready needs a hit to join."""
    from arke import discovery
    doc = {"Peer": {
        "a": {"HostName": "forge-a", "TailscaleIPs": ["100.64.0.1"], "Online": True, "Tags": ["tag:forge"]},
        "b": {"HostName": "forge-b", "TailscaleIPs": ["100.64.0.2"], "Online": True, "Tags": ["tag:forge"]},
    }}
    monkeypatch.setattr(discovery, "spec", lambda: {"tag": "tag:forge", "port": 8000})
    monkeypatch.setattr(discovery, "headers", lambda: {})
    monkeypatch.setattr(discovery, "_status_json", lambda s: doc)
    monkeypatch.setattr(discovery, "_peers", {})
    monkeypatch.setattr(discovery, "_peers_at", 0.0)
    verdict = {"http://100.64.0.1:8000": (True, None), "http://100.64.0.2:8000": (False, "timed out")}
    monkeypatch.setattr(discovery, "_healthy", lambda url, hdrs: verdict[url])

    discovery.refresh()
    assert sorted(discovery.servers()) == ["forge-a"]          # b never answered: not in
    verdict["http://100.64.0.1:8000"] = (False, "timed out")     # a misses once
    discovery.refresh()
    assert sorted(discovery.servers()) == ["forge-a"]          # still in, on one strike
    assert "probe miss 1/2" in discovery.snapshot()["peers"]["forge-a"]["error"]
    discovery.refresh()                                          # a misses twice
    assert discovery.servers() == {}
    verdict["http://100.64.0.1:8000"] = (True, None)             # a answers again
    discovery.refresh()
    assert sorted(discovery.servers()) == ["forge-a"]
    assert discovery.snapshot()["peers"]["forge-a"]["error"] is None


def test_group_tags_replace_the_advertised_class_tags_with_the_true_one():
    """One forge key = every node advertises all three tags (Tailscale demands the
    key's exact set). apply_group_tags puts the class tag Salad knows back on."""
    from arke import discovery
    found = discovery.parse_peers({"Peer": {
        "a": {"HostName": "forge-aaaa-1", "TailscaleIPs": ["100.64.0.1"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-3090", "tag:forge-5090"]},
        "b": {"HostName": "forge-bbbb-2", "TailscaleIPs": ["100.64.0.2"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-3090", "tag:forge-5090"]},
        "c": {"HostName": "forge-cccc-3", "TailscaleIPs": ["100.64.0.3"], "Online": True,
              "Tags": ["tag:forge", "tag:forge-3090", "tag:forge-5090"]},
    }}, tag="tag:forge", port=8000)
    discovery.apply_group_tags(found, {"aaaa-1": "tag:forge-5090", "bbbb-2": "tag:forge-3090"},
                               {"tag:forge-3090", "tag:forge-5090"})
    assert found["forge-aaaa-1"]["tags"] == ["tag:forge", "tag:forge-5090"]
    assert found["forge-bbbb-2"]["tags"] == ["tag:forge", "tag:forge-3090"]
    assert found["forge-cccc-3"]["tags"] == ["tag:forge", "tag:forge-3090", "tag:forge-5090"]  # unknown: untouched
