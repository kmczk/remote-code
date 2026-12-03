"""通知の中継を通す送り方（apns.py の relay）の試し。python3 test_apns_relay.py
手元に中継のまねのサーバを立て、送る鍵・中身・410 と 401 で端末を消すこと・鍵の無い端末を直に送らないことを見る"""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import apns

KEY = "rcr_" + "A" * 43
GONE = "rcr_" + "G" * 43
UNKNOWN = "rcr_" + "U" * 43


class Relay(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        auth = self.headers.get("authorization", "")
        Relay.calls.append((self.path, auth, body))
        code = {"Bearer " + KEY: 200, "Bearer " + GONE: 410, "Bearer " + UNKNOWN: 401}.get(auth, 400)
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": code == 200, "reason": "Unregistered" if code == 410 else ""}).encode())

    def log_message(self, *a):
        pass


class RelayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Relay)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.cfg = {"push_relay": f"http://127.0.0.1:{cls.srv.server_port}", "apns_topic": "jp.kmczk.remotecode"}

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Relay.calls.clear()

    def test_ready_and_url(self):
        self.assertTrue(apns.ready(self.cfg))
        self.assertFalse(apns.direct_ready(self.cfg))
        self.assertEqual(apns.relay_url({"push_relay": "http://example.com"}), "")   # https 以外は使わない
        self.assertEqual(apns.relay_url({"push_relay": "https://relay.example.workers.dev/"}), "https://relay.example.workers.dev")

    def test_send_all_routes(self):
        devs = {"a" * 64: {"relay_key": KEY, "mac": "https://m.example/", "mac_name": "仕事の Mac"},
                "b" * 64: {"relay_key": GONE}, "c" * 64: {"relay_key": UNKNOWN}, "d" * 64: {}}
        r = apns.send_all(self.cfg, devs, {"title": "承認待ち", "body": "x", "url": "/?open=term:abc", "kind": "承認待ち", "conv": "会話"})
        self.assertEqual(r["sent"], 1)
        self.assertEqual(sorted(r["dead"]), ["b" * 64, "c" * 64])   # 410 と 401 は消す
        self.assertEqual(len(r["errors"]), 1)   # 鍵の無い端末は、この Mac に Apple の鍵も無いので送らない
        self.assertEqual(len(Relay.calls), 3)
        path, auth, body = next(c for c in Relay.calls if c[1] == "Bearer " + KEY)
        self.assertEqual(path, "/v1/send")
        self.assertEqual(body["collapse_id"], "term-abc")
        self.assertEqual(body["body"]["aps"]["alert"]["subtitle"], "承認待ち · 仕事の Mac")
        self.assertNotIn("a" * 64, json.dumps(body))   # 端末のトークンを中継に渡さない

    def test_badge(self):
        r = apns.send_badge(self.cfg, {"a" * 64: {"relay_key": KEY}}, 3)
        self.assertEqual(r["sent"], 1)
        self.assertEqual(Relay.calls[0][2]["body"]["aps"], {"badge": 3})

    def test_bad_key_not_sent(self):
        code, reason = apns.send_relay(self.cfg, "nope", {"aps": {}})
        self.assertEqual(code, 0)
        self.assertEqual(Relay.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
