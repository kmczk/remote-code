#!/usr/bin/env python3
"""Mac タブ（builtin/mactab.py）の試し。補助プログラムにつながず、命令の変換と置き場の決め方だけを見る。

- 補助プログラムが caps（media・syskey）を持つときは、メディアキー・OS のショートカットを補助プログラムへの命令にする
  （配る Mac ではサーバ本体に許可を持たせない。工程表 4-11）
- 持たない古い補助プログラムのときは、今までどおりサーバ本体から呼ぶ（本人の Mac）
- 置き場: config の mactab_dir → extensions/mactab（本人の Mac）→ mactab/（配る Mac）
"""
import importlib.util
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
