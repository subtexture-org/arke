"""arke.gen against two stand-in ComfyUI servers on local ports. Stdlib only:

    .venv/bin/python -m unittest tests.test_gen
"""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from arke import config, gen


def _stub(name: str, pending: int, want_auth: str | None = None):
    """A server that answers /queue like ComfyUI and echoes everything else."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, body: bytes, ctype="application/json", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _handle(self):
            if want_auth and self.headers.get("Authorization") != want_auth:
                return self._send(401, b"no")
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            if self.path == "/queue":
                return self._send(200, json.dumps(
                    {"queue_running": [], "queue_pending": [[i] for i in range(pending)]}).encode())
            if self.path.startswith("/view"):
                return self._send(200, b"\x00\x01mp4bytes", "video/mp4",
                                  {"Content-Disposition": 'filename="clip.mp4"'})
            if self.path == "/teapot":
                return self._send(418, b'{"error": "upstream said so"}')
            self._send(200, json.dumps({"server": name, "method": self.command, "path": self.path,
                                        "ctype": self.headers.get("Content-Type"),
                                        "auth": self.headers.get("Authorization"),
                                        "key": self.headers.get("X-Api-Key"),
                                        "async": self.headers.get("X-Async"),
                                        "body": body.decode("latin-1")}).encode())
        do_GET = do_POST = do_PUT = do_DELETE = _handle

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class GenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import base64
        import os
        import tempfile
        cls.auth = tempfile.NamedTemporaryFile("w", suffix=".auth", delete=False)
        cls.auth.write("user:secret\n")
        cls.auth.close()
        want = "Basic " + base64.b64encode(b"user:secret").decode()
        cls.busy, cls.idle = _stub("busy", 3), _stub("idle", 0, want_auth=want)
        cls.key = tempfile.NamedTemporaryFile("w", suffix=".key", delete=False)
        cls.key.write("sk-test\n")
        cls.key.close()
        os.chmod(cls.key.name, 0o600)
        os.chmod(cls.auth.name, 0o600)
        cls.cloud = _stub("cloud", 0)
        dead = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        cls.dead_port = dead.server_address[1]
        dead.server_close()
        config._cache = {"gen": {"kinds": {"vid": {
            "api": "comfyui", "probe_path": "/queue",
            "queue_fields": {"running": "queue_running", "pending": "queue_pending"},
            "servers": {
                "busy": {"url": f"http://127.0.0.1:{cls.busy.server_address[1]}",
                         "info": {"max_seconds": 15}},
                "idle": {"url": f"http://127.0.0.1:{cls.idle.server_address[1]}/",
                         "auth_file": cls.auth.name, "info": {"paid": True}},
                "dead": {"url": f"http://127.0.0.1:{cls.dead_port}"},
            }},
            "cloud": {"api": "provider", "probe_path": "/queue", "pass_headers": ["X-Async", "Authorization"],
                      "servers": {
                          "bearer": {"url": f"http://127.0.0.1:{cls.cloud.server_address[1]}",
                                     "auth_file": cls.key.name, "auth": "bearer"},
                          "header": {"url": f"http://127.0.0.1:{cls.cloud.server_address[1]}",
                                     "auth_file": cls.key.name, "auth": "header:X-Api-Key"},
                          "typo": {"url": f"http://127.0.0.1:{cls.cloud.server_address[1]}",
                                   "auth_file": cls.key.name, "auth": "bearre"},
                      }},
            "pic": {"api": "forge-neo", "probe_path": "/queue", "forward": False,
                    "servers": {"busy": {"url": f"http://127.0.0.1:{cls.busy.server_address[1]}"}}},
        }}}
        gen.refresh()
        cls.addClassCleanup(os.unlink, cls.auth.name)
        cls.addClassCleanup(os.unlink, cls.key.name)

    @classmethod
    def tearDownClass(cls):
        config._cache = None
        cls.busy.shutdown()
        cls.idle.shutdown()
        cls.cloud.shutdown()

    def test_table(self):
        k = gen.snapshot("vid")
        self.assertTrue(k["available"])
        self.assertEqual(k["api"], "comfyui")
        s = k["servers"]
        self.assertEqual((s["busy"]["up"], s["busy"]["pending"], s["busy"]["running"]), (True, 3, 0))
        self.assertEqual((s["idle"]["up"], s["idle"]["pending"]), (True, 0))
        self.assertFalse(s["dead"]["up"])
        self.assertIn("refused", s["dead"]["error"].lower())
        self.assertEqual(s["busy"]["info"], {"max_seconds": 15})
        self.assertNotIn("_auth", s["idle"])
        self.assertNotIn("secret", json.dumps(k))

    def test_listing_only_kind(self):
        k = gen.snapshot("pic")
        self.assertTrue(k["available"])
        self.assertFalse(k["forward"])
        self.assertTrue(k["servers"]["busy"]["up"])
        self.assertFalse(gen.forwards("pic"))
        self.assertTrue(gen.forwards("vid"))
        self.assertTrue(gen.snapshot("vid")["forward"])

    def test_pick_takes_the_shortest_queue(self):
        self.assertEqual(gen.pick("vid"), "idle")

    def test_forward_is_verbatim(self):
        raw = b'{"prompt": {"3": {"inputs": {"seed": 7}}},  "client_id":"x"}'
        status, body, hdrs = gen.forward("vid", "busy", gen.server("vid", "busy"), "prompt",
                                         method="POST", body=raw,
                                         content_type="application/json", query="a=1&b=%20")
        got = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(got["body"].encode("latin-1"), raw)
        self.assertEqual((got["method"], got["path"], got["ctype"]),
                         ("POST", "/prompt?a=1&b=%20", "application/json"))

    def test_auth_is_added_and_binary_comes_back(self):
        status, body, hdrs = gen.forward("vid", "idle", gen.server("vid", "idle"), "view",
                                         method="GET", body=None, content_type=None,
                                         query="filename=c.mp4&subfolder=video&type=output")
        self.assertEqual((status, body), (200, b"\x00\x01mp4bytes"))
        self.assertEqual(hdrs["content-type"], "video/mp4")
        self.assertEqual(hdrs["content-disposition"], 'filename="clip.mp4"')

    def test_upstream_error_status_is_an_answer(self):
        status, body, _ = gen.forward("vid", "busy", gen.server("vid", "busy"), "teapot",
                                      method="GET", body=None, content_type=None, query="")
        self.assertEqual((status, json.loads(body)), (418, {"error": "upstream said so"}))

    def test_unreachable_raises_and_marks_down(self):
        row = gen.server("vid", "dead")
        with self.assertRaises(gen.Unreachable):
            gen.forward("vid", "dead", row, "prompt", method="POST", body=b"{}",
                        content_type="application/json", query="")

    def _cloud(self, name, extra=None):
        _, body, _ = gen.forward("cloud", name, gen.server("cloud", name), "submit",
                                 method="POST", body=b"{}", content_type="application/json",
                                 query="", extra_headers=extra)
        return json.loads(body)

    def test_bearer_key(self):
        got = self._cloud("bearer")
        self.assertEqual((got["auth"], got["key"]), ("Bearer sk-test", None))

    def test_named_header_key(self):
        got = self._cloud("header")
        self.assertEqual((got["auth"], got["key"]), (None, "sk-test"))

    def test_unknown_auth_is_reported_down(self):
        row = gen.snapshot("cloud")["servers"]["typo"]
        self.assertFalse(row["up"])
        self.assertIn("unknown auth", row["error"])
        self.assertNotIn("sk-test", json.dumps(gen.snapshot("cloud")))

    def test_pass_headers_relay_but_never_authorization(self):
        self.assertEqual(gen.pass_headers("cloud"), ("X-Async",))
        self.assertEqual(gen.pass_headers("vid"), ())
        got = self._cloud("bearer", {"X-Async": "enable", "Authorization": "Bearer caller"})
        self.assertEqual((got["async"], got["auth"]), ("enable", "Bearer sk-test"))

    def test_tailscale_peers(self):
        status = {"Peer": {
            "a": {"HostName": "ltx-1", "Online": True, "TailscaleIPs": ["192.0.2.1", "fd7a::1"], "Tags": ["tag:ltx"]},
            "b": {"HostName": "ltx-2", "Online": False, "TailscaleIPs": ["192.0.2.2"]},
            "c": {"HostName": "percept-3", "Online": True, "TailscaleIPs": ["192.0.2.3"]},
        }}
        self.assertEqual(gen._tailscale_peers({"hostname_prefix": "ltx-", "port": 8000}, status),
                         {"ltx-1": "http://192.0.2.1:8000"})
        self.assertEqual(gen._tailscale_peers({"tag": "tag:ltx", "port": 9}, status),
                         {"ltx-1": "http://192.0.2.1:9"})


if __name__ == "__main__":
    unittest.main()
