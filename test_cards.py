#!/usr/bin/env python3
"""カードの口（cards.py、dist-api.md 7 章）の試し。標準の Python（3.9）で流す（更新の流れの tests_ok と同じ）。

- 形の確かめ: 4 種のカード・ボタン 3 種が通り、決まりの外（種類・字数・数・URL の頭・id の重なり）は理由つきで断る
- 置き場: 置く・置き換える・消す・チェック・ttl・20 枚まで・rev の増え方
- コマンド: 登録の読み方（形の合わない行を使わない）と、動かした結果・時間切れ
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cards  # noqa: E402

CHECK = {"kind": "checklist", "title": "今日やること",
         "items": [{"id": "a", "text": "見積を送る", "checked": True}, {"id": "b", "text": "請求書を作る", "checked": False}],
         "buttons": [{"label": "残りを頼む", "action": "ask", "text": "残りを進めて"},
                     {"label": "LINE で送る", "action": "open", "url": "https://line.me/R/msg/text/?abc"},
                     {"label": "Mac で送る", "action": "run", "command": "line-send"}]}


class Validate(unittest.TestCase):
    def test_four_kinds(self):
        self.assertEqual(cards.validate(CHECK)["items"][1], {"id": "b", "text": "請求書を作る", "checked": False})
        p = cards.validate({"kind": "progress", "title": "送る", "finish": 1796290000,
                            "steps": [{"name": "撮影", "state": "running", "done": 3, "total": 10, "extra": 1}]})
        self.assertEqual(p["steps"][0], {"name": "撮影", "state": "running", "done": 3, "total": 10})   # 決まりの外の欄は落とす
        self.assertEqual(cards.validate({"kind": "list", "items": [{"text": "x"}]})["items"], [{"text": "x"}])
        self.assertEqual(cards.validate({"kind": "links", "items": [{"text": "x", "url": "https://e.example/"}]})["items"][0]["url"],
                         "https://e.example/")

    def bad(self, card, word):
        with self.assertRaises(cards.CardError) as cm:
            cards.validate(card)
        self.assertIn(word, str(cm.exception))

    def test_rejects(self):
        self.bad({"kind": "table", "items": []}, "kind")
        self.bad({"kind": "list", "items": [{"text": "x" * 201}]}, "200 字")
        self.bad({"kind": "list", "items": [{"text": "x"}] * 51}, "50 個")
        self.bad({"kind": "links", "items": [{"text": "x", "url": "javascript:alert(1)"}]}, "https か http")
        self.bad({"kind": "checklist", "items": [{"id": "a", "text": "x", "checked": False}] * 2}, "重なって")
        self.bad({"kind": "checklist", "items": [{"id": "a b", "text": "x", "checked": False}]}, ".id")
        self.bad({"kind": "progress", "steps": [{"name": "x", "state": "waiting"}]}, "state")
        self.bad({**CHECK, "buttons": CHECK["buttons"] + [CHECK["buttons"][0]]}, "3 つまで")
        self.bad({**CHECK, "buttons": [{"label": "x", "action": "open", "url": "file:///etc/passwd"}]}, "url")
        self.bad({**CHECK, "buttons": [{"label": "x", "action": "run", "command": "rm -rf"}]}, "command")
        self.bad({**CHECK, "buttons": [{"label": "x", "action": "shell", "command": "a"}]}, "action")
        # 別のセッションを開くボタン（session）
        ok = cards.validate({**CHECK, "buttons": [{"label": "sample-app を開く", "action": "session", "session": "sample-app", "x": 1}]})
        self.assertEqual(ok["buttons"], [{"label": "sample-app を開く", "action": "session", "session": "sample-app"}])
        self.bad({**CHECK, "buttons": [{"label": "x", "action": "session"}]}, "session")
        self.bad({**CHECK, "buttons": [{"label": "x", "action": "session", "session": "a b"}]}, "session")
        self.bad({**CHECK, "buttons": [{"label": "x", "action": "session", "session": "x" * 33}]}, "session")
        self.assertIn("session", cards.ACTIONS)
        self.bad({"kind": "links", "items": [{"text": "x", "url": "https://e.example/" + "a" * 1000}] * 20}, "KB")   # 約 20KB


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = cards.Store(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_put_replace_delete_check(self):
        self.assertEqual(self.s.put("todo", "today", CHECK), 1)
        self.assertEqual(self.s.put("todo", "links", {"kind": "list", "items": [{"text": "x"}]}), 2)
        self.assertEqual(self.s.put("todo", "today", {**CHECK, "title": "明日"}), 3)
        got = self.s.get("todo")
        self.assertEqual([c["id"] for c in got["cards"]], ["today", "links"])   # 置き換えても順は保つ
        self.assertEqual(got["cards"][0]["title"], "明日")
        self.assertEqual(self.s.check("todo", "today", "b", True), 4)
        self.assertTrue(self.s.find("todo", "today")["items"][1]["checked"])
        with self.assertRaises(KeyError):
            self.s.check("todo", "today", "zz", True)
        with self.assertRaises(KeyError):
            self.s.check("todo", "none", "a", True)
        with self.assertRaises(cards.CardError):
            self.s.check("todo", "links", "a", True)
        self.assertEqual(self.s.put("todo", "links", None), 5)
        # ファイルから読み直しても同じ
        again = cards.Store(Path(self.tmp.name)).get("todo")
        self.assertEqual(again["rev"], 5)
        self.assertEqual([c["id"] for c in again["cards"]], ["today"])
        self.assertTrue(again["cards"][0]["items"][1]["checked"])

    def test_ttl_and_limit(self):
        self.s.put("t", "short", {"kind": "list", "items": [], "ttl": 0.05})
        self.assertEqual(len(self.s.get("t")["cards"]), 1)
        time.sleep(0.1)
        self.assertEqual(self.s.get("t")["cards"], [])
        for i in range(cards.MAX_CARDS):
            self.s.put("t", f"c{i}", {"kind": "list", "items": []})
        with self.assertRaises(cards.CardError):
            self.s.put("t", "over", {"kind": "list", "items": []})
        self.s.put("t", "c0", {"kind": "list", "items": [{"text": "置き換えは通る"}]})


class Commands(unittest.TestCase):
    def test_load_and_run(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "card-commands.json"
            f.write_text(json.dumps({
                "ok": {"argv": ["/bin/sh", "-c", "echo $RC_SESSION $RC_CARD $RC_BUTTON"]},
                "slow": {"argv": ["/bin/sleep", "5"], "timeout": 0.3},
                "huge": {"argv": ["/bin/echo"], "timeout": 99999},
                "bad name": {"argv": ["/bin/echo"]},
                "noargv": {"argv": []},
                "notlist": {"argv": "/bin/echo"},
            }))
            reg = cards.load_commands(f)
            self.assertEqual(sorted(reg), ["huge", "ok", "slow"])
            self.assertEqual(reg["huge"]["timeout"], cards.RUN_TIMEOUT_MAX)
            r = cards.run_command(reg["ok"], {"RC_SESSION": "s", "RC_CARD": "c", "RC_BUTTON": "2"}, Path(t))
            self.assertEqual((r["ok"], r["code"], r["out"].strip()), (True, 0, "s c 2"))
            r = cards.run_command(reg["slow"], {}, Path(t))
            self.assertEqual((r["ok"], r["code"]), (False, None))
            self.assertIn("時間切れ", r["error"])
            self.assertEqual(cards.load_commands(Path(t) / "none.json"), {})


if __name__ == "__main__":
    unittest.main(verbosity=0 if "-q" in sys.argv else 1, argv=[sys.argv[0]])
