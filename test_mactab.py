#!/usr/bin/env python3
"""Mac タブ（builtin/mactab.py）の試し。補助プログラムにつながず、命令の変換と置き場の決め方だけを見る。

- 補助プログラムが caps（media・syskey）を持つときは、メディアキー・OS のショートカットを補助プログラムへの命令にする
  （配る Mac ではサーバ本体に許可を持たせない。工程表 4-11）
- 持たない古い補助プログラムのときは、今までどおりサーバ本体から呼ぶ（本人の Mac）
- 置き場: config の mactab_dir → extensions/mactab（本人の Mac）→ mactab/（配る Mac）
"""
import importlib.util
import json
import time
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load():
    spec = importlib.util.spec_from_file_location("mactab_under_test", HERE / "builtin" / "mactab.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Translate(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.calls = []
        self.m._run_media = lambda k, tag: self.calls.append(("media", k))
        self.m._run_osascript = lambda s, tag: self.calls.append(("osa", s))

    def with_caps(self, caps):
        self.m._has = lambda c: c in caps

    def test_helper_media_and_fn_row(self):
        self.with_caps({"media", "syskey", "focus", "hot"})
        self.assertEqual(self.m._translate({"type": "down", "vk": 111, "mods": {}}), [{"t": "media", "k": 0}])   # F12 音量上げ
        self.assertEqual(self.m._translate({"type": "down", "vk": 99, "mods": {}}), [{"t": "syskey", "vk": 160, "mods": {}}])   # F3
        self.assertEqual(self.m._translate({"type": "down", "vk": 118, "mods": {}}), [{"t": "syskey", "vk": 49, "mods": {"meta": True}}])   # F4
        self.assertEqual(self.m._translate({"type": "up", "vk": 111, "mods": {}}), [])
        self.assertEqual(self.calls, [])   # サーバ本体からは何も起こさない

    def test_helper_sys_key_releases_mods_first(self):
        self.with_caps({"syskey"})
        out = self.m._sys_key(124, {"ctrl": True})
        self.assertTrue(all(c["t"] == "key" and c["down"] is False for c in out[:-1]))
        self.assertEqual(out[-1], {"t": "syskey", "vk": 124, "mods": {"ctrl": True, "alt": False, "shift": False, "meta": False}})
        self.assertEqual(self.calls, [])

    def test_old_helper_falls_back(self):
        self.with_caps(set())
        self.assertEqual(self.m._translate({"type": "down", "vk": 111, "mods": {}}), [])
        self.assertEqual(self.m._translate({"type": "down", "vk": 99, "mods": {}}), [])
        self.assertEqual(self.calls[0], ("media", 0))
        self.assertEqual(self.calls[1][0], "osa")

    def test_fn_held_sends_plain_f_key(self):
        self.with_caps({"media", "syskey"})
        out = self.m._translate({"type": "down", "vk": 111, "mods": {"fn": True}})
        self.assertEqual(out[0]["t"], "key")


class NoRepeatedOsascript(unittest.TestCase):
    """繰り返し呼ばれる所（入力欄の判定・画面の大きさ・カーソル）から osascript を起動しない。
    System Events を呼ぶ osascript は起動のたびに WindowServer にポートを 1 個残し、上限に届くと WindowServer が止まる（2026-12-04）"""

    def setUp(self):
        self.m = load()
        self.spawned = []
        real = self.m.subprocess.run

        def run(args, *a, **k):
            self.spawned.append(args)
            return real(["true"], *a, **k)
        self.m.subprocess.run = run
        self.m.subprocess.Popen = lambda args, *a, **k: self.spawned.append(args)

    def test_cursor_without_coregraphics(self):
        self.m._cursor_fast = lambda: None
        self.assertIsNone(self.m._cursor())
        self.assertEqual(self.spawned, [])

    def test_display_size_without_coregraphics(self):
        class Broken:
            def __getattr__(self, name):
                raise OSError("no CoreGraphics")
        self.m._cgd = Broken()
        self.assertEqual(self.m._display_size(), (2048.0, 1332.0))
        self.assertEqual(self.spawned, [])

    def test_focus_poll_has_no_osascript(self):
        import inspect
        self.assertNotIn("subprocess", inspect.getsource(self.m._focus_poll))   # 補助プログラムに頼むだけで、プロセスを起動しない


class ScreenFromMemory(unittest.TestCase):
    """画面の枚は補助プログラムのメモリから .screen.sock で受け取り、ディスクに書かない。
    見ている印（.want）は 1 秒に 1 回まで、caffeinate は 20 秒に 1 回までしか起こさない"""

    def setUp(self):
        import socket as so
        import threading
        self.m = load()
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.m.HERE, self.m.FRAME, self.m.WANT, self.m.SCREEN_SOCK = d, d / ".frame.jpg", d / ".want", d / ".screen.sock"
        self.spawned = []
        self.m.subprocess.Popen = lambda args, *a, **k: self.spawned.append(args)
        self.frame = (0.0, b"")
        srv = so.socket(so.AF_UNIX, so.SOCK_STREAM)
        srv.bind(str(self.m.SCREEN_SOCK))
        srv.listen(4)
        self.srv = srv

        def serve():
            while True:
                try:
                    c, _ = srv.accept()
                except OSError:
                    return
                req = json.loads(c.makefile("rb").readline())
                at, data = self.frame
                if req["t"] == "stat":
                    c.sendall(json.dumps({"ok": True, "at": at, "frames": 1}).encode() + b"\n")
                else:
                    body = data if at > req["after"] + 1e-5 else b""
                    c.sendall(json.dumps({"ok": True, "at": at, "len": len(body)}).encode() + b"\n" + body)
                c.close()
        threading.Thread(target=serve, daemon=True).start()

    def tearDown(self):
        self.srv.close()
        self.tmp.cleanup()

    def test_frame_comes_from_socket(self):
        self.frame = (1796356930.981806, b"\xff\xd8jpeg")
        self.assertEqual(self.m._next_frame(0.0, 0.0), (1796356930.981806, b"\xff\xd8jpeg"))
        self.assertIsNone(self.m._next_frame(1796356930.981806, 0.0))   # 同じ枚は返さない
        self.assertEqual(self.m._screen_stat(), 1796356930.981806)
        self.assertFalse(self.m.FRAME.exists())   # 枚をディスクに書かない

    def test_want_and_caffeinate_are_rate_limited(self):
        touched = []

        class Want:
            def touch(self):
                touched.append(time.time())
        self.m.WANT = Want()
        for _ in range(200):
            self.m._touch_want()
        self.assertEqual(len(touched), 1)
        self.assertEqual(len(self.spawned), 1)

    def test_old_helper_file_still_read(self):
        os.unlink(self.m.SCREEN_SOCK)
        self.m.FRAME.write_bytes(b"\xff\xd8old")
        got = self.m._next_frame(0.0, 0.0)
        self.assertEqual(got[1], b"\xff\xd8old")


class Folder(unittest.TestCase):
    def test_defaults(self):
        m = load()
        with tempfile.TemporaryDirectory() as t:
            m.BASE = Path(t)
            m._set_dir({})
            self.assertEqual(m.HERE, Path(t) / "mactab")
            (Path(t) / "extensions" / "mactab").mkdir(parents=True)
            m._set_dir({})
            self.assertEqual(m.HERE, Path(t) / "extensions" / "mactab")
            m._set_dir({"mactab_dir": "other"})
            self.assertEqual(m.HERE, Path(t) / "other")
            self.assertEqual(m.SOCK, Path(t) / "other" / ".inject.sock")


if __name__ == "__main__":
    unittest.main(verbosity=0 if "-q" in sys.argv else 1, argv=[sys.argv[0]])
