"""サーバの記録（server.log・計測用の追記のログ）と添付（uploads/）が、使う人の Mac で際限なく増えないようにする。

2026-12-04 開発に使っている Mac の server.log が 2.2GB（1 日約 200MB）になっていた。行の 99% は、アプリが数秒ごとに呼ぶ口
（Mac タブの画面 frame.jpg・状態・一覧）の成功したアクセスログで、配る形も同じ作りだった。

- quiet_access_log: 成功した（400 未満の）GET・HEAD・OPTIONS と、数秒ごとに来る POST（QUIET_POST）のアクセスログの行を出さない。
  4xx・5xx のアクセスログ、Traceback、print の行（[run] など）は残す（scripts/selfcheck.sh が tail -200 で数える）
- start_rotation: launchd が標準出力・標準エラーを向けたファイル（server.log）が LOG_MAX を超えたら server.log.1 に回し、
  新しい server.log を開き直して 1 番・2 番に付け直す。残るのは server.log と server.log.1 の 2 つで、合わせて LOG_MAX の 2 倍で止まる
- append_capped: 計測用の追記のログ（send-debug.log）を、上限を超えたら古い半分を捨てて足す
- prune_uploads: 添付を、UPLOAD_KEEP_DAYS より古い物と、合計が UPLOAD_MAX を超えた分の古い順に消す（KEEP_RECENT_DAYS 以内の物は残す）
- trim_in_place・start_trimming: ほかのプロセスが書き続ける記録（launchd が補助プログラムの標準出力を向けた mactab/screen.log など・
  update.log）を、名前を替えずに古い半分を捨てて詰める。launchd は標準出力のファイルを追記（O_APPEND）で開くので、詰めた後の行は
  詰めた後ろに足される（2026-12-04 に一時的な launchd のジョブで確かめた。空白の穴はできない）
"""
from __future__ import annotations

import logging
import os
import stat
import sys
import threading
import time
from pathlib import Path

LOG_MAX = 5 * 1024 * 1024          # server.log を回す大きさ。server.log と server.log.1 で合わせて 10MB まで
CHECK_EVERY = 30                   # 大きさを見る間隔（秒）
QUIET_POST = frozenset({"/api/progress", "/api/ext/mactab/input"})   # 数秒ごと・指の動きごとに来る POST
DEBUG_LOG_MAX = 1024 * 1024        # 計測用の追記のログの上限

UPLOAD_KEEP_DAYS = 90              # これより古い添付は消す
UPLOAD_MAX = 2 * 1024 ** 3         # 添付の合計の上限。超えた分を古い順に消す
KEEP_RECENT_DAYS = 7               # 合計が上限を超えても、これより新しい添付は消さない
PRUNE_EVERY = 6 * 3600
TRIM_MAX = 1024 * 1024             # 補助プログラムなどの記録の上限（1 つにつき）
TRIM_EVERY = 600


class QuietAccess(logging.Filter):
    """uvicorn のアクセスログ（args = 相手・メソッド・道・HTTP の版・状態の番号）のうち、ポーリングの成功の行を落とす"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            _client, method, path, _ver, status = record.args
            status = int(status)
        except (TypeError, ValueError):
            return True
        if status >= 400:
            return True
        if method in ("GET", "HEAD", "OPTIONS"):
            return False
        return str(path).split("?", 1)[0] not in QUIET_POST


def quiet_access_log() -> None:
    lg = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, QuietAccess) for f in lg.filters):
        lg.addFilter(QuietAccess())


def _same(fd: int, st: os.stat_result) -> bool:
    try:
        s = os.fstat(fd)
    except OSError:
        return False
    return stat.S_ISREG(s.st_mode) and (s.st_dev, s.st_ino) == (st.st_dev, st.st_ino)


def rotate_once(path: Path, max_bytes: int = LOG_MAX) -> bool:
    """標準出力が path を指していて max_bytes 以上なら、path.1 に回して開き直す。回したら True。
    端末やパイプに出しているとき（手で起こしたとき）と、標準出力が別のファイルのときは何もしない"""
    try:
        ps = path.stat()
    except OSError:
        return False
    if not _same(1, ps) or ps.st_size < max_bytes:
        return False
    err_too = _same(2, ps)
    for s in (sys.stdout, sys.stderr):
        try:
            s.flush()
        except Exception:
            pass
    os.replace(path, path.with_name(path.name + ".1"))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.dup2(fd, 1)
        if err_too:
            os.dup2(fd, 2)
    finally:
        os.close(fd)
    print(f"[log] {path.name} が {ps.st_size / 1048576:.1f}MB になったので {path.name}.1 に回しました", flush=True)
    return True


def start_rotation(path: Path, max_bytes: int = LOG_MAX, every: float = CHECK_EVERY) -> None:
    def loop():
        while True:
            try:
                rotate_once(path, max_bytes)
            except Exception as e:     # 記録の都合でサーバを止めない
                print(f"[log] {path.name} を回せませんでした: {e!r}", flush=True)
            time.sleep(every)
    threading.Thread(target=loop, daemon=True, name="log-rotation").start()


def append_capped(path: Path, line: str, max_bytes: int = DEBUG_LOG_MAX) -> None:
    """1 行足す。max_bytes を超えたら、古い半分（行の切れ目まで）を捨てる"""
    with open(path, "a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")
    if path.stat().st_size > max_bytes:
        data = path.read_bytes()
        rest = data[len(data) // 2:]
        cut = rest.find(b"\n")
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(rest[cut + 1:] if cut >= 0 else b"")
        os.replace(tmp, path)


def prune_uploads(folder: Path, now: float | None = None, keep_days: int = UPLOAD_KEEP_DAYS,
                  max_total: int = UPLOAD_MAX, keep_recent_days: int = KEEP_RECENT_DAYS) -> list[str]:
    """消したファイルの名前を返す。消すのは folder の直下の通常のファイルだけ（リンク・フォルダは触らない）"""
    now = time.time() if now is None else now
    try:
        entries = [e for e in os.scandir(folder) if e.is_file(follow_symlinks=False)]
    except FileNotFoundError:
        return []
    files = sorted(((e.stat(follow_symlinks=False).st_mtime, e.stat(follow_symlinks=False).st_size, e.name) for e in entries))
    removed: list[str] = []
    total = sum(s for _, s, _ in files)
    for mtime, size, name in files:     # 古い順
        age = now - mtime
        too_old = age > keep_days * 86400
        over = total > max_total and age > keep_recent_days * 86400
        if not (too_old or over):
            continue
        try:
            os.unlink(folder / name)
        except OSError:
            continue
        total -= size
        removed.append(name)
    return removed


def start_upload_pruning(folder: Path, every: float = PRUNE_EVERY) -> None:
    def loop():
        while True:
            try:
                gone = prune_uploads(folder)
                if gone:
                    print(f"[uploads] 古い添付を {len(gone)} 件消しました（{UPLOAD_KEEP_DAYS} 日より前か、合計 {UPLOAD_MAX // 1024 ** 3}GB を超えた分）", flush=True)
            except Exception as e:
                print(f"[uploads] 古い添付を消せませんでした: {e!r}", flush=True)
            time.sleep(every)
    threading.Thread(target=loop, daemon=True, name="upload-pruning").start()


def trim_in_place(path: Path, max_bytes: int = TRIM_MAX) -> bool:
    """max_bytes を超えていたら、新しい半分（行の切れ目から）だけを残して詰める。詰めたら True。
    名前を替えないので、ファイルを開いたまま追記しているプロセス（launchd の標準出力）もそのまま書き続けられる"""
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size <= max_bytes:
        return False
    with open(path, "r+b") as f:
        f.seek(max(0, size - max_bytes // 2))
        tail = f.read()
        cut = tail.find(b"\n")
        tail = tail[cut + 1:] if cut >= 0 else b""
        f.seek(0)
        f.write(tail)
        f.truncate()
    return True


def start_trimming(paths: list[Path], max_bytes: int = TRIM_MAX, every: float = TRIM_EVERY) -> None:
    def loop():
        while True:
            for p in paths:
                try:
                    trim_in_place(p, max_bytes)
                except Exception as e:
                    print(f"[log] {p.name} を詰められませんでした: {e!r}", flush=True)
            time.sleep(every)
    threading.Thread(target=loop, daemon=True, name="log-trimming").start()
