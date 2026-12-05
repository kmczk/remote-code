# /// script
# requires-python = ">=3.11"
# dependencies = ["fastapi", "uvicorn", "websockets"]
# ///
"""term_relay — ttyd 1.7.7 と同じ話し方のターミナルの口（ttyd の置き換え。2026-11-12）。

なぜ: ttyd 1.7.7（brew 1.7.7_11）は WebSocket を閉じるたびに疑似端末（/dev/ptmx）を 1 つ閉じずに残し、
プロセスの fd の上限 256 に達してターミナルが開けなくなった（2026-11-12 朝）。

使い方は 2 通り:
  1. server.py に載せる:  from term_relay import router as term_relay_router
                          app.include_router(term_relay_router)     # app.mount("/", StaticFiles…) より前に
     → /term2/（ページ）・/term2/token・/term2/ws
  2. 単独で動かす（別プロセス・別 port。試験と、server.py から切り離す形の両方に使う）:
     uv run term_relay.py --port 7690 --prefix ""      → /・/token・/ws（ttyd と同じ並び）
     uv run term_relay.py --port 8788                   → /term2/…

話し方（ttyd 1.7.7 の実物に合わせた。2026-11-12 に 127.0.0.1:7682 に立てた ttyd と並べて確かめた）:
  WebSocket の副プロトコルは tty（無ければ断る）。URL の arg=… は順に COMMAND の後ろに足す（ttyd の -a）。
  つないだ側 → こちら: 最初に JSON {"AuthToken","columns","rows"}（"{" で始まる）。これで端末を起こす。
    "0"+バイト列 打った文字 / "1"+{"columns","rows"} 大きさ / "2" 一時停止 / "3" 再開
  こちら → つないだ側（どれもバイナリ）: "1"+窓の題 → "2"+設定の JSON → 以後 "0"+画面に出すバイト列
  子（term-attach.sh）が終わったら閉じる: 終了コード 0 なら 1000、それ以外は 1011（ttyd は 1006 を書くが
  1006 は送ってはいけない番号なので 1011 にした。どちらもページは自動でつなぎ直し、アプリは待ってつなぎ直す）。

後始末（どの終わり方でも同じ道を通る。_Pty.hangup と _Pty._reap）:
  組（setsid で子が作る。pgid = 子の pid）に SIGHUP と SIGCONT → 疑似端末の fd を閉じる（端末のハングアップでも
  SIGHUP が届く）→ 3 秒で終わらなければ組に SIGKILL。子の終わりは専用のスレッドが kqueue（NOTE_EXIT）で待ち、
  回収（waitpid）の直前に組へもう一度 SIGHUP（同じ組に残ったものを終わらせる）。tmux のサーバは setsid で
  別の組にいるので巻き込まない。サーバが止まるときは on_shutdown と atexit で残りの組に SIGHUP を送る。
"""
from __future__ import annotations

import asyncio
import atexit
import errno
import fcntl
import json
import logging
import logging.handlers
import os
import select
import signal
import socket
import struct
import termios
import threading
import time
from pathlib import Path

from fastapi import APIRouter, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response

APP_DIR = Path(__file__).resolve().parent
INDEX_HTML = APP_DIR / "ttyd-index.html"
DEFAULT_COMMAND = ["/bin/bash", str(APP_DIR / "scripts" / "term-attach.sh")]
DEFAULT_LOG = APP_DIR / "term-relay.log"

# ttyd の -t（~/Library/LaunchAgents/com.remotecode.ttyd.plist と同じ値。2026-11-12 に写した。
# 並びも ttyd が返す JSON と同じ）。config.json の theme（teal）とは今は合っていない（plist が古い）
PREFS = {
    "fontSize": 16,
    "disableLeaveAlert": True,
    "theme": {
        "background": "#121017", "foreground": "#ece9f2", "cursor": "#0A84FF",
        "cursorAccent": "#121017", "selectionBackground": "#102d51",
        "black": "#1c1923", "brightBlack": "#5a5266", "blue": "#47a3ff",
        "brightBlue": "#78bbff", "magenta": "#0A84FF", "brightMagenta": "#47a3ff",
    },
}

# 種類（先頭 1 バイト）
IN_INPUT, IN_RESIZE, IN_PAUSE, IN_RESUME, IN_JSON = b"0"[0], b"1"[0], b"2"[0], b"3"[0], b"{"[0]
OUT_OUTPUT, OUT_TITLE, OUT_PREFS = b"0", b"1", b"2"

READ_CHUNK = 65536          # 1 回に読む量（= 1 つの "0" の大きさの上限）
HIGH_WATER = 64 * 1024      # 送り先の書き込み待ちがこれを超えたら疑似端末を読むのを止める（ttyd は lws の writable 待ち）
MAX_SESSIONS = 32           # 同時に開ける端末の上限（Mac 全体の疑似端末 511 を食い尽くさないため）
MAX_ARGS, MAX_ARG_LEN = 16, 256
KILL_AFTER = 3.0            # SIGHUP で終わらなければ SIGKILL を送るまでの秒

_SESSIONS: set["_Pty"] = set()
_SESSIONS_LOCK = threading.Lock()

log = logging.getLogger("term_relay")


def _setup_log(path: Path | None) -> None:
    if log.handlers or path is None:
        return
    # 1MB で term-relay.log.1 に回す（2 つで 2MB まで。使う人の Mac で際限なく増やさない）
    h = logging.handlers.RotatingFileHandler(path, maxBytes=1024 * 1024, backupCount=1, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False


def _json_c(v) -> str:
    """json-c の既定の書き方（ttyd の設定の JSON と同じ字面: {"a": 1, …} の外側に空白）"""
    if isinstance(v, dict):
        if not v:
            return "{ }"
        return "{ " + ", ".join(f"{json.dumps(k)}: {_json_c(x)}" for k, x in v.items()) + " }"
    return json.dumps(v, ensure_ascii=False)


def _child_env() -> dict[str, str]:
    """子に渡す環境。server.py（uv run）の仮想環境の跡を消して TERM を足す（ttyd は自分の環境＋TERM=xterm-256color）"""
    env = dict(os.environ)
    venv = env.pop("VIRTUAL_ENV", None)
    for k in ("UV", "UV_RUN_RECURSION_DEPTH", "PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE"):
        env.pop(k, None)
    if venv and "PATH" in env:
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if not p.startswith(venv))
    env["TERM"] = "xterm-256color"
    return env


def _clamp(v, default: int) -> int:
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return default
    return n if 0 < n <= 2000 else default


# 子に既定の扱いへ戻させるシグナル（Python は SIGPIPE を無視にしている。subprocess の restore_signals と同じ考え）
_SIGDEF = [s for s in range(1, signal.NSIG) if s not in (signal.SIGKILL, signal.SIGSTOP)]


class _Pty:
    """疑似端末 1 つと、その上で動く子 1 つ（の組）"""

    def __init__(self, argv: list[str], cols: int, rows: int, env: dict[str, str], peer: str):
        self.loop = asyncio.get_running_loop()
        self.argv, self.peer = argv, peer
        self.fd = -1
        self.pid = 0
        self.exit_code: int | None = None
        self.exited: asyncio.Future = self.loop.create_future()
        self.flowing = asyncio.Event()
        self.flowing.set()
        self._lock = threading.Lock()
        self._reaped = False
        self._hung = False
        self.started = time.monotonic()

        master, slave = os.openpty()          # どちらも子に引き継がれない（Python の fd は既定で close-on-exec）
        try:
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.set_blocking(master, False)
            name = os.ttyname(slave)
            # 子は setsid で新しい組の頭になり、端末を名前で開き直して制御端末にする（macOS は開いた時点で付く）。
            # fork せずに posix_spawn で起こす（スレッドのあるサーバの中で fork 後に Python を走らせない）
            self.pid = os.posix_spawn(
                argv[0], argv, env, setsid=True, setsigdef=_SIGDEF, setsigmask=(),
                file_actions=[(os.POSIX_SPAWN_OPEN, 0, name, os.O_RDWR, 0),
                              (os.POSIX_SPAWN_DUP2, 0, 1), (os.POSIX_SPAWN_DUP2, 0, 2)])
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.fd = master
        with _SESSIONS_LOCK:
            _SESSIONS.add(self)
        threading.Thread(target=self._reap, name=f"term-relay-reap-{self.pid}", daemon=True).start()

    # ---- 子の終わりを待って回収する（専用スレッド）----
    def _reap(self) -> None:
        kq = None
        try:
            kq = select.kqueue()
            try:
                kq.control([select.kevent(self.pid, select.KQ_FILTER_PROC,
                                          select.KQ_EV_ADD | select.KQ_EV_ONESHOT, select.KQ_NOTE_EXIT)], 0)
                kq.control(None, 1)            # 終わるまで待つ（まだ回収しないので pid は他に使われない）
            except ProcessLookupError:
                pass                           # もう終わっていた
        except Exception as e:                 # kqueue が使えなくても下の waitpid で待てる
            log.info("reap pid=%s kqueue failed: %r", self.pid, e)
        finally:
            if kq is not None:
                kq.close()
        with self._lock:
            try:
                os.killpg(self.pid, signal.SIGHUP)   # 同じ組に残ったもの（tmux attach など）も終わらせる
            except OSError:
                pass
            try:
                _, st = os.waitpid(self.pid, 0)
                code = os.waitstatus_to_exitcode(st)
            except ChildProcessError:
                code = None
            self._reaped = True
        self.exit_code = code
        with _SESSIONS_LOCK:
            _SESSIONS.discard(self)
        try:
            self.loop.call_soon_threadsafe(self._set_exited)
        except RuntimeError:
            pass                               # イベントループがもう無い（サーバの終わり）

    def _set_exited(self) -> None:
        if not self.exited.done():
            self.exited.set_result(self.exit_code)

    def signal(self, sig: int) -> None:
        with self._lock:
            if self._reaped:
                return
            try:
                os.killpg(self.pid, sig)
            except OSError:
                pass

    # ---- 読み書き ----
    async def read(self) -> bytes:
        """出力を 1 回分。終わり（子が端末を閉じた）は b''"""
        while True:
            try:
                return os.read(self.fd, READ_CHUNK)
            except BlockingIOError:
                pass
            except OSError as e:
                if e.errno in (errno.EIO, errno.EBADF, errno.ENXIO):
                    return b""
                raise
            fut = self.loop.create_future()
            self.loop.add_reader(self.fd, lambda: fut.done() or fut.set_result(None))
            try:
                await fut
            finally:
                self.loop.remove_reader(self.fd)

    async def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view and self.fd >= 0:
            try:
                view = view[os.write(self.fd, view):]
                continue
            except BlockingIOError:
                pass
            except OSError as e:
                if e.errno in (errno.EIO, errno.EBADF, errno.ENXIO):
                    return
                raise
            fut = self.loop.create_future()
            self.loop.add_writer(self.fd, lambda: fut.done() or fut.set_result(None))
            try:
                await fut
            finally:
                self.loop.remove_writer(self.fd)

    def resize(self, cols: int, rows: int) -> None:
        if self.fd >= 0:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    # ---- 後始末（同期。何度呼んでもよい。読み書きのタスクを止めてから呼ぶ）----
    def hangup(self) -> None:
        if self._hung:
            return
        self._hung = True
        self.signal(signal.SIGHUP)
        self.signal(signal.SIGCONT)           # 止められていた子にも SIGHUP が届くように
        fd, self.fd = self.fd, -1
        if fd >= 0:
            for rm in (self.loop.remove_reader, self.loop.remove_writer):
                try:
                    rm(fd)
                except Exception:
                    pass
            try:
                os.close(fd)                  # 端末のハングアップ（制御端末なので組に SIGHUP）
            except OSError:
                pass
        t = threading.Timer(KILL_AFTER, self.signal, args=(signal.SIGKILL,))
        t.daemon = True
        t.start()


def _hangup_all(reason: str) -> None:
    with _SESSIONS_LOCK:
        left = list(_SESSIONS)
    for p in left:
        log.info("%s: hangup pid=%s", reason, p.pid)
        try:
            p.hangup()
        except Exception:
            p.signal(signal.SIGHUP)


atexit.register(_hangup_all, "atexit")


def _find_transport(ws: WebSocket):
    """送り先の書き込み待ちの量を見るための transport（uvicorn の WebSocket の口のもの）。
    ASGI には「送り終わりを待つ」が無いので、uvicorn が ASGI アプリを走らせているタスクの coroutine から取る。
    見つからなければ None（そのときは読む速さを絞らない）"""
    try:
        coro = asyncio.current_task().get_coro()
        proto = coro.cr_frame.f_locals.get("self")
        tr = getattr(proto, "transport", None)
        if tr is not None and hasattr(tr, "get_write_buffer_size"):
            return tr
    except Exception:
        pass
    return None


async def _recv(ws: WebSocket) -> bytes | None:
    """1 通。閉じたら None"""
    m = await ws.receive()
    if m["type"] == "websocket.disconnect":
        return None
    b = m.get("bytes")
    if b is not None:
        return b
    t = m.get("text")
    return t.encode("utf-8") if t is not None else b""


def create_router(prefix: str = "/term2", command: list[str] | None = None,
                  log_path: Path | None = DEFAULT_LOG) -> APIRouter:
    """ttyd と同じ並びの口。prefix="" なら /・/token・/ws（ttyd と同じ）"""
    _setup_log(log_path)
    command = list(command or DEFAULT_COMMAND)
    title = f"{' '.join(command)} ({socket.gethostname()})".encode("utf-8")
    prefs = _json_c(PREFS).encode("utf-8")
    router = APIRouter(on_shutdown=[lambda: _hangup_all("shutdown")])
    p = prefix.rstrip("/")

    async def index():
        if not INDEX_HTML.is_file():   # ブラウザで開くターミナルのページ。配る物には入れていない（アプリは /ws と /token だけ使う）
            return Response(status_code=404)
        return FileResponse(INDEX_HTML, media_type="text/html")

    async def token():
        return Response(content=b'{"token": ""}', media_type="application/json;charset=utf-8")

    async def status():
        with _SESSIONS_LOCK:
            live = [{"pid": s.pid, "peer": s.peer, "args": s.argv[len(command):],
                     "seconds": round(time.monotonic() - s.started)} for s in _SESSIONS]
        try:
            fds = len(os.listdir("/dev/fd"))
        except OSError:
            fds = -1
        return JSONResponse({"sessions": live, "fds": fds})

    async def ws_endpoint(ws: WebSocket):
        peer = f"{ws.client.host}:{ws.client.port}" if ws.client else "?"
        if "tty" not in ws.scope.get("subprotocols", []):
            await ws.close(code=1002)        # accept 前に閉じる → HTTP 403（ttyd も tty 以外は受けない）
            return
        args = [a[:MAX_ARG_LEN] for a in ws.query_params.getlist("arg")][:MAX_ARGS]
        await ws.accept(subprotocol="tty")
        pty: _Pty | None = None
        tasks: list[asyncio.Task] = []
        how = "?"
        try:
            # 最初の JSON（"{" で始まる）を待つ。端末を起こす前に来たほかの種類は捨てる（ttyd もプロセスが無い間は捨てる）
            while True:
                data = await _recv(ws)
                if data is None:
                    how = "closed before hello"
                    return
                if data[:1] == b"{":
                    break
            try:
                hello = json.loads(data.decode("utf-8", "replace"))
            except ValueError:
                hello = {}
            if not isinstance(hello, dict):
                hello = {}
            cols, rows = _clamp(hello.get("columns"), 80), _clamp(hello.get("rows"), 24)
            with _SESSIONS_LOCK:
                busy = len(_SESSIONS)
            if busy >= MAX_SESSIONS:
                how = f"refused: {busy} sessions"
                await ws.close(code=1013)
                return
            try:
                pty = _Pty(command + args, cols, rows, _child_env(), peer)
            except OSError as e:
                how = f"spawn failed: {e!r}"
                await ws.close(code=1011)
                return
            log.info("open pid=%s peer=%s args=%s size=%sx%s live=%s", pty.pid, peer, args, cols, rows, busy + 1)
            await ws.send_bytes(OUT_TITLE + title)
            await ws.send_bytes(OUT_PREFS + prefs)
            transport = _find_transport(ws)

            async def pump_out():
                while True:
                    await pty.flowing.wait()
                    if transport is not None:
                        while transport.get_write_buffer_size() > HIGH_WATER and not transport.is_closing():
                            await asyncio.sleep(0.01)
                    data = await pty.read()
                    if not data:
                        return "eof"
                    await ws.send_bytes(OUT_OUTPUT + data)

            async def pump_in():
                while True:
                    data = await _recv(ws)
                    if data is None:
                        return "client closed"
                    if not data:
                        continue
                    kind = data[0]
                    if kind == IN_INPUT:
                        await pty.write(data[1:])
                    elif kind == IN_RESIZE:
                        try:
                            j = json.loads(data[1:].decode("utf-8", "replace"))
                        except ValueError:
                            continue
                        if isinstance(j, dict):
                            c = _clamp(j.get("columns"), 0) or cols
                            r = _clamp(j.get("rows"), 0) or rows
                            try:
                                pty.resize(c, r)
                            except OSError:
                                pass
                    elif kind == IN_PAUSE:
                        pty.flowing.clear()
                    elif kind == IN_RESUME:
                        pty.flowing.set()
                    # "{"（2 通目以降の JSON）とほかの種類は捨てる（ttyd と同じ）

            out_t, in_t = asyncio.create_task(pump_out()), asyncio.create_task(pump_in())
            tasks = [out_t, in_t]
            done, _ = await asyncio.wait({out_t, in_t, pty.exited}, return_when=asyncio.FIRST_COMPLETED)
            if in_t in done:
                how = in_t.result() if not in_t.exception() else f"recv error {in_t.exception()!r}"
                return
            if out_t in done and out_t.exception() is not None:
                how = f"send error {out_t.exception()!r}"
                return
            # 子が終わった（または端末を閉じた）: 残りの出力を送り切ってから閉じる
            if not out_t.done():
                await asyncio.wait({out_t}, timeout=1.0)
            if not pty.exited.done():
                await asyncio.wait({pty.exited}, timeout=2.0)
            code = 1000 if pty.exit_code == 0 else 1011
            how = f"child exited code={pty.exit_code}"
            try:
                await ws.close(code=code)
            except Exception:
                pass
        except Exception as e:
            how = f"error {e!r}"
            raise
        finally:
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if pty is not None:
                pty.hangup()
                log.info("close pid=%s peer=%s how=%s after=%.1fs", pty.pid, peer, how, time.monotonic() - pty.started)

    router.add_api_route(p + "/", index, methods=["GET"], include_in_schema=False)
    if p:
        router.add_api_route(p, index, methods=["GET"], include_in_schema=False)
    router.add_api_route(p + "/token", token, methods=["GET"], include_in_schema=False)
    router.add_api_route(p + "/status", status, methods=["GET"], include_in_schema=False)
    router.add_api_websocket_route(p + "/ws", ws_endpoint)
    return router


# server.py から include する口（/term2/…）。単独で動かすときは作らない（本番のログを開かないため）
if __name__ != "__main__":
    router = create_router()


if __name__ == "__main__":
    import argparse

    import uvicorn
    from fastapi import FastAPI

    ap = argparse.ArgumentParser(description="term_relay を単独で動かす")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--prefix", default="/term2", help='"" なら ttyd と同じ /・/token・/ws')
    ap.add_argument("--log", default=str(DEFAULT_LOG))
    ap.add_argument("--command", nargs="+", help="起こすコマンド（既定は bash scripts/term-attach.sh）")
    ap.add_argument("--auth", default=str(APP_DIR / "auth.json"),
                    help="アクセストークンの置き場（rc_auth.py。server.py と同じ auth.json を読むだけ）。空なら照合しない（試験用）")
    ap.add_argument("--ping", type=float, default=5.0,
                    help="ping の間隔と返事待ちの秒（既定 5＋5。黙って消えた相手を約 10 秒で片付ける。ttyd とほぼ同じ。"
                         "uvicorn の既定のままだと 20＋20 で約 40 秒）")
    a = ap.parse_args()
    app = FastAPI(title="term_relay")
    app.include_router(create_router(a.prefix, a.command, Path(a.log)))
    if a.auth:
        # Tailscale 越しの要求は、サーバと同じアクセストークンで照合する（工程表 4-2）。書くのはサーバだけで、ここは読むだけ
        import sys
        sys.path.insert(0, str(APP_DIR))
        import rc_auth
        app.add_middleware(rc_auth.AuthMiddleware, store=rc_auth.Store(Path(a.auth), readonly=True))
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning",
                ws_ping_interval=a.ping, ws_ping_timeout=a.ping)
