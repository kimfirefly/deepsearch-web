import contextlib
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import server as app  # noqa: E402

FAKE_KEY = "sk" + "-" + "x" * 24
FILE_KEY = "fk" + "-" + "y" * 24
DSH_KEY = "dk" + "-" + "z" * 24


class MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        host = self.headers.get("Host", "")
        if not host.startswith("127.0.0.1:"):
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError:
            parsed = None
        self.server.requests.append({
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "host": host,
            "body": parsed,
            "raw": raw,
        })
        status, ctype, payload, delay = self.server.behavior
        if delay:
            time.sleep(delay)
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


def make_mock_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstreamHandler)
    srv.daemon_threads = True
    srv.requests = []
    srv.behavior = (200, "application/json", {"results": [{"title": "ok"}]}, 0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    return srv, t, "http://127.0.0.1:%d" % srv.server_address[1]


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.mock, self.mock_thread, self.mock_url = make_mock_server()
        self.addCleanup(self._stop_mock)
        app.CACHE._d.clear()
        self.srv = app.Server(
            ("127.0.0.1", 0),
            api_key=FAKE_KEY,
            key_source="env:DEEPSEEK_API_KEY",
            upstream_base=self.mock_url,
            http_timeout=3.0,
        )
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.srv_thread.start()
        self.addCleanup(self._stop_app)
        self.base_url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def _stop_app(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv_thread.join(timeout=5)
        self.assertFalse(self.srv_thread.is_alive(), "app server thread did not exit")

    def _stop_mock(self):
        self.mock.shutdown()
        self.mock.server_close()
        self.mock_thread.join(timeout=5)
        self.assertFalse(self.mock_thread.is_alive(), "mock server thread did not exit")

    def request(self, method, path, body=None, raw_body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        try:
            hdrs = dict(headers or {})
            data = raw_body
            if body is not None:
                data = json.dumps(body).encode("utf-8")
            if data is not None and "Content-Type" not in hdrs:
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def raw_get(self, target):
        with socket.create_connection(("127.0.0.1", self.srv.server_address[1]), timeout=5) as sock:
            req = ("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nConnection: close\r\n\r\n"
                   % (target, self.srv.server_address[1])).encode("ascii")
            sock.sendall(req)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks)
        head, _, body = raw.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        return status, body

    # ---------------- 静态资源与路由 ----------------
    def test_static_index_js_css_match_disk(self):
        cases = [
            ("/", "index.html", "text/html"),
            ("/index.html", "index.html", "text/html"),
            ("/app.js", "app.js", "javascript"),
            ("/style.css", "style.css", "text/css"),
        ]
        for url, fname, ctype in cases:
            st, hdrs, raw = self.request("GET", url)
            self.assertEqual(st, 200, url)
            self.assertIn(ctype, hdrs["Content-Type"])
            self.assertEqual(raw, (ROOT / "static" / fname).read_bytes())

    def test_unknown_api_routes_and_server_py(self):
        for method, path in [("GET", "/api/nope"), ("POST", "/api/nope"), ("GET", "/api/search")]:
            st, hdrs, raw = self.request(method, path, body={} if method == "POST" else None)
            self.assertEqual(st, 404)
            self.assertIn("application/json", hdrs["Content-Type"])
        st, body = self.raw_get("/server.py")
        self.assertEqual(st, 404)
        self.assertNotIn(b"def call_api", body)

    def test_path_traversal_attempts_blocked(self):
        secret_marker = b"#!/usr/bin/env python3"
        targets = [
            "/../server.py",
            "/%2e%2e/server.py",
            "/..%2f..%2fserver.py",
            "/..%5c..%5cserver.py",
            "/..%5cserver.py",
            "/..\\server.py",
            "/static/../../server.py",
            "/%2e%2e%2fserver.py",
            "/index.html%00.py",
        ]
        for t in targets:
            st, body = self.raw_get(t)
            self.assertIn(st, (403, 404), (t, st))
            self.assertNotIn(secret_marker, body, t)
            self.assertNotIn(b"call_api", body, t)

    def test_health_does_not_leak_full_key(self):
        st, _, raw = self.request("GET", "/api/health")
        self.assertEqual(st, 200)
        data = json.loads(raw)
        self.assertTrue(data["hasKey"])
        self.assertNotIn(FAKE_KEY.encode(), raw)

    # ---------------- 密钥解析纯函数 ----------------
    def test_key_priority_env_over_file(self):
        home = self.tmp_path / "home"
        home.mkdir()
        (home / ".deepseek_key").write_text(FILE_KEY + "\n", encoding="utf-8")
        key, src = app.resolve_api_key(env={"DEEPSEEK_API_KEY": FAKE_KEY}, user_home=home)
        self.assertEqual((key, src), (FAKE_KEY, "env:DEEPSEEK_API_KEY"))

    def test_key_file_fallback_and_missing_key(self):
        home = self.tmp_path / "home"
        home.mkdir()
        self.assertEqual(app.resolve_api_key(env={}, user_home=home), (None, None))
        (home / ".deepseek_key").write_text("'" + FILE_KEY + "'\n", encoding="utf-8")
        key, src = app.resolve_api_key(env={"DEEPSEEK_API_KEY": "  "}, user_home=home)
        self.assertEqual((key, src), (FILE_KEY, "~/.deepseek_key"))

    def test_dsh_credentials_opt_in_only(self):
        home = self.tmp_path / "home"
        dsh = self.tmp_path / "dsh"
        home.mkdir()
        dsh.mkdir()
        (dsh / ".credentials.yaml").write_text(
            "version: 1\nrefs:\n  DEEPSEEK_API_KEY: " + DSH_KEY + "\nother:\n  X: y\n",
            encoding="utf-8",
        )
        self.assertEqual(
            app.resolve_api_key(env={}, user_home=home, dsh_home=dsh, allow_dsh=False),
            (None, None),
        )
        key, src = app.resolve_api_key(env={}, user_home=home, dsh_home=dsh, allow_dsh=True)
        self.assertEqual(key, DSH_KEY)
        self.assertEqual(src, "dsh-credentials")

    def test_upstream_base_resolution_and_normalization(self):
        self.assertEqual(app.resolve_upstream_base(None, {}), "https://api.deepseek.com")
        self.assertEqual(
            app.resolve_upstream_base(None, {"DEEPSEARCH_UPSTREAM": "http://127.0.0.1:9999/"}),
            "http://127.0.0.1:9999",
        )
        self.assertEqual(
            app.resolve_upstream_base("http://127.0.0.1:8888//", {"DEEPSEARCH_UPSTREAM": "http://127.0.0.1:9999"}),
            "http://127.0.0.1:8888",
        )

    def test_no_key_does_not_call_upstream(self):
        self.srv.api_key = None
        for path, body in [("/api/search", {"query": "abc"}), ("/api/fetch", {"url": "https://example.com"})]:
            st, hdrs, raw = self.request("POST", path, body=body)
            self.assertGreaterEqual(st, 400)
            self.assertIn("application/json", hdrs["Content-Type"])
            self.assertFalse(json.loads(raw)["ok"])
        self.assertEqual(len(self.mock.requests), 0)

    # ---------------- 正常代理 ----------------
    def test_search_proxy_happy_path(self):
        payload = {"results": [{"title": "R1", "url": "https://example.com/1"}], "extra": 1}
        self.mock.behavior = (200, "application/json", payload, 0)
        sent = {"query": "hello world", "count": 7, "need_content": True}
        st, hdrs, raw = self.request("POST", "/api/search", body=sent)
        self.assertEqual(st, 200)
        self.assertIn("application/json", hdrs["Content-Type"])
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertTrue(data["billable"])
        self.assertEqual(data["data"], payload)
        self.assertEqual(len(self.mock.requests), 1)
        rec = self.mock.requests[0]
        self.assertEqual(rec["path"], "/v1/tools/search")
        self.assertEqual(rec["auth"], "Bearer " + FAKE_KEY)
        self.assertEqual(rec["body"], sent)
        self.assertTrue(rec["host"].startswith("127.0.0.1:"))

    def test_fetch_proxy_happy_path(self):
        payload = {"url": "https://example.com/a", "content": "page text"}
        self.mock.behavior = (200, "application/json", payload, 0)
        sent = {"url": "https://example.com/a"}
        st, _, raw = self.request("POST", "/api/fetch?foo=bar", body=sent)
        self.assertEqual(st, 200)
        data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertEqual(data["data"], payload)
        rec = self.mock.requests[0]
        self.assertEqual(rec["path"], "/v1/tools/fetch")
        self.assertEqual(rec["auth"], "Bearer " + FAKE_KEY)
        self.assertEqual(rec["body"], sent)

    # ---------------- 参数错误 ----------------
    def test_bad_json_empty_body_and_non_object(self):
        for raw_body in [b"", b"{broken", b"[1, 2]", b'"str"']:
            st, hdrs, raw = self.request("POST", "/api/search", raw_body=raw_body)
            self.assertEqual(st, 400, raw_body)
            self.assertIn("application/json", hdrs["Content-Type"])
            self.assertIn("error", json.loads(raw))
        self.assertEqual(len(self.mock.requests), 0)

    def test_missing_fields_return_400(self):
        for path, body in [("/api/search", {}), ("/api/search", {"query": "  "}), ("/api/fetch", {}), ("/api/fetch", {"url": ""})]:
            st, _, raw = self.request("POST", path, body=body)
            self.assertEqual(st, 400)
            self.assertFalse(json.loads(raw)["ok"])
        self.assertEqual(len(self.mock.requests), 0)

    # ---------------- 上游异常与脱敏 ----------------
    def test_upstream_401_json_error_redacts_key(self):
        self.mock.behavior = (401, "application/json", {"error": {"message": "bad key " + FAKE_KEY}}, 0)
        st, _, raw = self.request("POST", "/api/search", body={"query": "auth-fail-test"})
        self.assertEqual(st, 401)
        self.assertNotIn(FAKE_KEY.encode(), raw)
        body = json.loads(raw)
        self.assertFalse(body["ok"])
        self.assertIn("[REDACTED]", body["error"])

    def test_upstream_500_echo_key_redacted_and_stderr_clean(self):
        self.mock.behavior = (500, "text/plain", ("boom bearer=" + FAKE_KEY).encode("utf-8"), 0)
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            st, _, raw = self.request("POST", "/api/search", body={"query": "err-echo-test"})
        self.assertEqual(st, 500)
        self.assertNotIn(FAKE_KEY.encode(), raw)
        self.assertNotIn(FAKE_KEY, err_buf.getvalue())
        self.assertFalse(json.loads(raw)["ok"])
        self.assertEqual(self.mock.requests[0]["auth"], "Bearer " + FAKE_KEY)

    def test_upstream_timeout_returns_504(self):
        self.srv.http_timeout = 0.3
        self.mock.behavior = (200, "application/json", {"results": [1]}, 1.2)
        t0 = time.monotonic()
        st, hdrs, raw = self.request("POST", "/api/search", body={"query": "timeout-test-unique"})
        elapsed = time.monotonic() - t0
        self.assertEqual(st, 504)
        self.assertLess(elapsed, 3.0)
        self.assertIn("application/json", hdrs["Content-Type"])
        self.assertFalse(json.loads(raw)["ok"])

    def test_upstream_non_json_200_returns_502(self):
        self.mock.behavior = (200, "text/html", b"<html>not json</html>", 0)
        st, _, raw = self.request("POST", "/api/search", body={"query": "nonjson-test-unique"})
        self.assertEqual(st, 502)
        body = json.loads(raw)
        self.assertFalse(body["ok"])
        self.assertIn("JSON", body["error"])

    def test_upstream_connection_refused_returns_502(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
        s.close()
        self.srv.upstream_base = "http://127.0.0.1:%d" % dead_port
        st, _, raw = self.request("POST", "/api/fetch", body={"url": "https://example.com/refused-test"})
        self.assertEqual(st, 502)
        self.assertFalse(json.loads(raw)["ok"])
        self.assertEqual(len(self.mock.requests), 0)

    def test_server_threads_shutdown_cleanly_explicit(self):
        srv = app.Server(("127.0.0.1", 0), api_key=FAKE_KEY, upstream_base=self.mock_url)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)
        self.assertFalse(t.is_alive())

    def test_cli_subprocess_with_temp_userprofile_and_upstream(self):
        home = self.tmp_path / "sub_home"
        home.mkdir()
        (home / ".deepseek_key").write_text(FILE_KEY + "\n", encoding="utf-8")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SystemRoot": os.environ.get("SystemRoot", ""),
            "USERPROFILE": str(home),
            "HOME": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
            "DEEPSEARCH_UPSTREAM": self.mock_url + "/",
        }
        proc = subprocess.Popen(
            [sys.executable, "-B", str(ROOT / "server.py"), "--host", "127.0.0.1", "--port", str(port),
             "--upstream-base", self.mock_url],
            cwd=str(self.tmp_path), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            health = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                    conn.request("GET", "/api/health")
                    resp = conn.getresponse()
                    if resp.status == 200:
                        health = json.loads(resp.read())
                        conn.close()
                        break
                    conn.close()
                except OSError:
                    time.sleep(0.1)
            self.assertIsNotNone(health, "server subprocess did not become healthy")
            self.assertTrue(health["hasKey"])
            self.assertEqual(health["keySource"], "~/.deepseek_key")
        finally:
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate(timeout=5)
        self.assertNotIn(FAKE_KEY.encode(), out + err)
        self.assertNotIn(FILE_KEY.encode(), out + err)


if __name__ == "__main__":
    unittest.main()
