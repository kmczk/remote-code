#!/usr/bin/env python3
"""サーバの記録と添付が際限なく増えないこと（rc_log.py）の試し。2026-12-04 開発に使っている Mac の server.log が 2.2GB、uploads が 918MB になっていた。

- アクセスログ: ポーリングの成功の行は出さず、4xx・5xx と利用者の操作の POST は残す
- server.log: 標準出力が向いたファイルが上限を超えたら .1 に回し、回した後の行は新しいファイルに入る
- 計測用の追記のログ: 上限を超えたら古い半分を捨てる
- 添付: 期限より古い物と、合計の上限を超えた分の古い順に消す。新しい物は合計が超えていても残す
- 補助プログラムの記録（launchd の標準出力）: 名前を替えずに古い半分を捨てる。書き手が追記を続けても穴ができない
"""
import importlib.util
import logging
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load():
    spec = importlib.util.spec_from_file_location("rc_log_under_test", HERE / "rc_log.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def access(method, path, status):
    return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                             ("100.64.0.1:5000", method, path, "1.1", status), None)


class QuietAccess(unittest.TestCase):
    def setUp(self):
        self.f = load().QuietAccess()

    def test_polling_success_is_dropped(self):
        self.assertFalse(self.f.filter(access("GET", "/api/ext/mactab/frame.jpg?after=1.0&wait=8", 200)))
        self.assertFalse(self.f.filter(access("GET", "/api/ext/mactab/frame.jpg?after=1.0&wait=8", 204)))
        self.assertFalse(self.f.filter(access("GET", "/api/term/claude-sessions", 200)))
        self.assertFalse(self.f.filter(access("POST", "/api/progress", 200)))
        self.assertFalse(self.f.filter(access("POST", "/api/ext/mactab/input", 200)))

    def test_errors_and_actions_are_kept(self):
        self.assertTrue(self.f.filter(access("GET", "/api/ext/mactab/frame.jpg", 500)))
        self.assertTrue(self.f.filter(access("GET", "/api/features", 403)))
        self.assertTrue(self.f.filter(access("POST", "/api/term/send", 200)))
        self.assertTrue(self.f.filter(access("POST", "/api/term/kill", 200)))

    def test_other_lines_are_kept(self):
        r = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "something else", None, None)
        self.assertTrue(self.f.filter(r))


ROTATE_CHILD = r"""
import sys, importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("rc_log", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
log = Path(sys.argv[2])
print("old " * 300, flush=True)
sys.stderr.write("err-old\n"); sys.stderr.flush()
print("rotated" if m.rotate_once(log, 1000) else "kept", flush=True)
print("new line", flush=True)
sys.stderr.write("err-new\n"); sys.stderr.flush()
print("again" if m.rotate_once(log, 1000) else "small", flush=True)
"""


class Rotation(unittest.TestCase):
    def run_child(self, log, stdout):
        return subprocess.run([sys.executable, "-c", ROTATE_CHILD, str(HERE / "rc_log.py"), str(log)],
                              stdout=stdout, stderr=subprocess.STDOUT, timeout=30)

    def test_rotates_launchd_style_log(self):
        with tempfile.TemporaryDirectory() as t:
            log = Path(t) / "server.log"
            with open(log, "a") as f:      # launchd と同じく、標準出力と標準エラーを同じファイルに向ける
                self.run_child(log, f)
            old = (Path(t) / "server.log.1").read_text()
            new = log.read_text()
            self.assertIn("old old", old)
            self.assertIn("err-old", old)
            self.assertNotIn("new line", old)
            self.assertIn("server.log.1 に回しました", new)
            self.assertIn("new line", new)
            self.assertIn("err-new", new)      # 標準エラーも新しいファイルに付け直した
            self.assertIn("small", new)        # 回した直後は小さいので回さない
            self.assertLess(log.stat().st_size, 1000)

    def test_pipe_is_left_alone(self):
        with tempfile.TemporaryDirectory() as t:
            log = Path(t) / "server.log"
            log.write_text("x" * 5000)         # 同じ名前のファイルがあっても、標準出力がそこを向いていなければ触らない
            out = self.run_child(log, subprocess.PIPE).stdout.decode()
            self.assertIn("kept", out)
            self.assertFalse((Path(t) / "server.log.1").exists())
            self.assertEqual(log.stat().st_size, 5000)


class AppendCapped(unittest.TestCase):
    def test_keeps_newest_half(self):
        m = load()
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "send-debug.log"
            for i in range(400):
                m.append_capped(p, f'{{"n": {i}}}', max_bytes=2000)
            self.assertLessEqual(p.stat().st_size, 2000)
            lines = p.read_text().splitlines()
            self.assertEqual(lines[-1], '{"n": 399}')
            self.assertTrue(all(l.startswith('{"n": ') and l.endswith("}") for l in lines))   # 行の途中で切らない


TRIM_WRITER = r"""
import os, sys, time
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)   # launchd の StandardOutPath と同じ開き方
for i in range(60):
    os.write(fd, f"line {i:03d} {'x' * 60}\n".encode())
    time.sleep(0.02)
"""


class TrimInPlace(unittest.TestCase):
    def test_keeps_newest_half_while_writer_appends(self):
        m = load()
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "screen.log"
            w = subprocess.Popen([sys.executable, "-c", TRIM_WRITER, str(p)])
            for _ in range(200):          # 上限の 1000 バイトを超えるまで待つ（書き手はまだ書いている）
                if p.exists() and p.stat().st_size > 1500:
                    break
                time.sleep(0.02)
            self.assertTrue(m.trim_in_place(p, max_bytes=1000))
            w.wait(timeout=30)
            data = p.read_bytes()
            self.assertNotIn(b"\0", data)                     # 書き手の続きは詰めた後ろに足される（空白の穴ができない）
            lines = data.decode().splitlines()
            self.assertTrue(all(l.startswith("line ") for l in lines))   # 行の途中で切らない
            self.assertEqual(lines[-1][:8], "line 059")
            self.assertNotIn("line 000", lines[0])

    def test_small_or_missing_is_left_alone(self):
        m = load()
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "update.log"
            p.write_text("short\n")
            self.assertFalse(m.trim_in_place(p, max_bytes=1000))
            self.assertEqual(p.read_text(), "short\n")
            self.assertFalse(m.trim_in_place(Path(t) / "missing.log"))


class PruneUploads(unittest.TestCase):
    def make(self, d, name, size, age_days, now):
        p = d / name
        p.write_bytes(b"x" * size)
        os.utime(p, (now - age_days * 86400, now - age_days * 86400))

    def test_age_and_total(self):
        m = load()
        now = time.time()
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            self.make(d, "aaaaaaaaaaaa.png", 10, 120, now)     # 期限（90 日）より古い
            self.make(d, "bbbbbbbbbbbb.zip", 600, 40, now)     # 合計が上限を超えた分の古い順
            self.make(d, "cccccccccccc.jpg", 300, 20, now)
            self.make(d, "dddddddddddd.zip", 900, 1, now)      # 7 日以内は合計が超えていても残す
            (d / "sub").mkdir()
            gone = m.prune_uploads(d, now=now, max_total=1000)
            self.assertEqual(sorted(gone), ["aaaaaaaaaaaa.png", "bbbbbbbbbbbb.zip", "cccccccccccc.jpg"])
            self.assertEqual(sorted(x.name for x in d.iterdir()), ["dddddddddddd.zip", "sub"])

    def test_small_and_recent_are_kept(self):
        m = load()
        now = time.time()
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            self.make(d, "aaaaaaaaaaaa.png", 10, 60, now)
            self.make(d, "bbbbbbbbbbbb.png", 10, 0, now)
            self.assertEqual(m.prune_uploads(d, now=now), [])
            self.assertEqual(m.prune_uploads(d / "missing", now=now), [])


if __name__ == "__main__":
    unittest.main(verbosity=0 if "-q" in sys.argv else 1, argv=[sys.argv[0]])
