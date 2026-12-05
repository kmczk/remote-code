#!/usr/bin/env python3
"""接続診断（scripts/netdiag.py）の切断の数え方と、Tailscale の CLI に渡す環境のテスト。

30 秒ごとの記録のうち 1 回だけの時間切れ（13:21:45、Apple の確認用ページ）が
「Mac がインターネットに届かない」の切断として 24 時間出続けた。あわせて、launchd から起動したサーバと記録では Tailscale の CLI が
TERM の無い環境で「The Tailscale GUI failed to start」だけを返し、Tailscale と iPhone への道が読めていなかった。
- 切断は 2 回続けて悪いときだけ数える（MIN_BAD_ROWS）。続いている物は ongoing
- Tailscale の CLI には TERM を渡す（無ければ dumb）
"""
import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load():
    spec = importlib.util.spec_from_file_location("netdiag_under_test", HERE / "scripts" / "netdiag.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def row(t, **kw):
    d = {"ts": dt.datetime.fromtimestamp(t).isoformat(timespec="seconds"), "net_ok": True, "ts_state": "Running", "ts_online": True,
         "phone": "iphone", "phone_online": True}
    d.update(kw)
    return d


class Outages(unittest.TestCase):
    def run_rows(self, rows):
        m = load()
        with tempfile.TemporaryDirectory() as t:
            m.LOGDIR = Path(t)
            with open(Path(t) / f"{dt.date.today().isoformat()}.jsonl", "w") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            return m.outages(24)

    def test_single_timeout_is_not_an_outage(self):
        now = time.time() - 3600
        rows = [row(now + i * 30) for i in range(10)]
        rows[4]["net_ok"] = False          # 1 回だけの時間切れ（2026-12-04 13:21:45 と同じ形）
        self.assertEqual(self.run_rows(rows), [])

    def test_two_in_a_row_is_an_outage(self):
        now = time.time() - 3600
        rows = [row(now + i * 30) for i in range(10)]
        rows[4]["net_ok"] = rows[5]["net_ok"] = False
        out = self.run_rows(rows)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["key"], "internet")
        self.assertFalse(out[0]["ongoing"])
        self.assertEqual(out[0]["minutes"], 1.0)

    def test_ongoing(self):
        now = time.time() - 300
        rows = [row(now + i * 30) for i in range(6)]
        for r in rows[3:]:
            r["phone_online"] = False
        out = self.run_rows(rows)
        self.assertEqual([(o["key"], o["ongoing"], o["to_s"]) for o in out], [("phone", True, "続いている")])

    def test_unread_tailscale_is_not_counted(self):
        now = time.time() - 3600
        rows = [row(now + i * 30, ts_state="", ts_online=False) for i in range(5)]
        self.assertEqual(self.run_rows(rows), [])


class TailscaleEnv(unittest.TestCase):
    def test_term_is_added_when_missing(self):
        m = load()
        old = os.environ.pop("TERM", None)
        try:
            self.assertEqual(m._ts_env()["TERM"], "dumb")
            os.environ["TERM"] = "xterm-256color"
            self.assertEqual(m._ts_env()["TERM"], "xterm-256color")
        finally:
            os.environ.pop("TERM", None)
            if old is not None:
                os.environ["TERM"] = old


if __name__ == "__main__":
    unittest.main(verbosity=0 if "-q" in sys.argv else 1, argv=[sys.argv[0]])
