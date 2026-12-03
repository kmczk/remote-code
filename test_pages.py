#!/usr/bin/env python3
"""資料のフォルダとページの値（pages.py、dist-api.md 7 章の 7-4・7-5）の試し。標準の Python（3.9）で流す。

- フォルダを選ぶ: 家の下の、あって隠しでないフォルダだけ。家そのもの・外・隠しは断る
- /share/ のパス: フォルダの外（..・別名）・隠しの名前は返さない。フォルダは index.html
- ページの値: 書いて読める、rev が増える、64KB を超える・JSON でない本文は断る
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pages  # noqa: E402


class Pages(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "home"
        self.root = self.home / "pages"
        (self.root / "todo").mkdir(parents=True)
        (self.root / "todo" / "index.html").write_text("<title>t</title>")
        (self.root / "a.html").write_text("a")
        (self.root / ".secret").mkdir()
        (self.root / ".secret" / "x.html").write_text("x")
        (self.home / ".config").mkdir()
        (self.home / "outside.html").write_text("o")
        os.symlink(self.home / "outside.html", self.root / "link.html")

    def tearDown(self):
        self.tmp.cleanup()

    def test_choose_dir(self):
        self.assertEqual(pages.choose_dir(self.home, str(self.root)), self.root)
        self.assertEqual(pages.choose_dir(self.home, "pages"), self.root)
        for bad, word in ((str(self.home), "家のフォルダそのもの"), ("/tmp", "家のフォルダの下"),
                          (str(self.home / ".config"), "隠し"), (str(self.home / "none"), "ありません"), ("", "指定")):
            with self.assertRaises(ValueError) as cm:
                pages.choose_dir(self.home, bad)
            self.assertIn(word, str(cm.exception), bad)

    def test_resolve(self):
        self.assertEqual(pages.resolve(self.root, "a.html"), self.root / "a.html")
        self.assertEqual(pages.resolve(self.root, "todo/"), self.root / "todo" / "index.html")
        self.assertEqual(pages.resolve(self.root, "todo"), self.root / "todo" / "index.html")
        for bad in ("../outside.html", "todo/../../outside.html", ".secret/x.html", "link.html", "none.html", "a.html\x00"):
            self.assertIsNone(pages.resolve(self.root, bad), bad)

    def test_values(self):
        v = pages.Values(Path(self.tmp.name) / "values")
        self.assertEqual(pages.page_key("/todo/index.html"), "todo/index.html")
        self.assertIsNone(pages.page_key("../x.html"))
        self.assertIsNone(pages.page_key(".secret/x.html"))
        self.assertEqual(v.get("a.html")["value"], None)
        self.assertEqual(v.set("a.html", b'{"done": ["x"]}'), 1)
        self.assertEqual(v.set("a.html", '{"done": ["x", "日本語"]}'.encode()), 2)
        got = pages.Values(Path(self.tmp.name) / "values").get("a.html")
        self.assertEqual((got["value"], got["rev"]), ({"done": ["x", "日本語"]}, 2))
        with self.assertRaises(ValueError):
            v.set("a.html", b"not json")
        with self.assertRaises(ValueError):
            v.set("a.html", b'"' + b"x" * pages.MAX_VALUE_BYTES + b'"')


if __name__ == "__main__":
    unittest.main(verbosity=0 if "-q" in sys.argv else 1, argv=[sys.argv[0]])
