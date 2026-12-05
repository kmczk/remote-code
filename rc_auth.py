"""ペアリングコードとアクセストークン（工程表 4-2）。Tailscale 越しに届いた要求を、端末ごとのアクセストークンで照合する。

要点:
  - 送り方: 見出し `Authorization: Bearer <アクセストークン>` か cookie `rc_auth`
  - Mac の中の要求（127.0.0.1 から届き、Tailscale serve が付ける見出しが無い）は照合しない（フック・rc-progress・launchd の通知）
  - サーバに置くのはアクセストークン・ペアリングコードの SHA-256 だけ（auth.json、git の外、権限 600）
  - mode "open": 照合しない（今までの動き）。アクセストークンの無い要求を数え、ページを開いたブラウザにはアクセストークンを cookie で渡す
    mode "required": Tailscale 越しの要求はすべてアクセストークンが要る
  - 種類: アクセストークンは device（アプリ）・web（ブラウザ）、ペアリングコードは pair（QR、24 時間・1 回きり）・fixed（手入力、審査のデモ）

server.py（FastAPI の app）と term_relay.py（別のプロセス、読むだけ）の両方から使う。標準のモジュールだけで書く。
auth.json は複数のプロセス（サーバ・ターミナルの中継・scripts/rc-auth）が触るので、書くときは毎回ロックを取って
ファイルから読み直し、変更を当ててから書く（_mutate）。読む側はファイルの更新時刻が変わったら読み直す。
"""
from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path

API_VERSION = 1          # 口の世代（dist-api.md 3 章。合わない形に変える時だけ上げる）
MIN_API = 1              # 今も受け付ける一番古い口の世代
COOKIE = "rc_auth"
COOKIE_MAX_AGE = 400 * 24 * 3600
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
TYPABLE_LEN = 24         # 手で打つペアリングコード（pair・fixed）の字数。base32 で 120 ビット
PAIR_TTL = 24 * 3600     # QR のペアリングコードの期限
FAIL_LIMIT = 20          # 同じ送り元からこの回数…
FAIL_WINDOW = 600        # …この秒数の中で違うアクセストークン・ペアリングコードが続いたら
BLOCK_SECS = 600         # この秒数は 429 で断る
TOUCH_FLUSH = 300        # 端末の最後の時刻を書き出す間隔（秒）
WEB_CAP = 20             # ブラウザのアクセストークンはこの数まで（古い物から外す）
GRACE = 300              # アクセストークンを新しくした後、古い物を使える秒（新しい物の返りを受け取れなかった時に、古い物でやり直せる）
PAIR_RETRY = 120         # QR のペアリングコードを使った後、同じ端末（device_id）がやり直せる秒
KINDS = ("device", "web", "pair", "fixed")

# 口（register）だけが FastAPI を使う。試験（test_auth.py）は標準のモジュールだけで動かすので、無ければ口を載せない。
# この形は `from __future__ import annotations` のせいで、型の名前をモジュールの上で引けないと FastAPI が読めない
try:
    from fastapi import HTTPException, Request
    from pydantic import BaseModel

    class Enroll(BaseModel):
        label: str = ""
        device_id: str = ""

    class Revoke(BaseModel):
        id: str
except ImportError:
    HTTPException = Request = BaseModel = Enroll = Revoke = None

# アクセストークンなしで呼べる所（ページの部品と、つながる前の確かめ）
PUBLIC_EXACT = {"/api/hello", "/auth/login", "/manifest.json", "/icon.svg", "/theme.css", "/favicon.ico"}
PUBLIC_PREFIX = ("/icon-",)
# QR・手入力のペアリングコード（pair・fixed）で呼べる所
PAIR_PATHS = {"/api/auth/enroll", "/api/auth/check", "/api/hello"}
# open の間に、ブラウザのアクセストークンを cookie で渡すページ
PAGE_PATHS = {"/", "/index.html"}

_FORWARD = {b"x-forwarded-for", b"x-forwarded-host", b"x-forwarded-proto", b"forwarded", b"x-real-ip"}
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def now_iso(ts: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(ts if ts is not None else time.time()).astimezone().isoformat(timespec="seconds")


# ---------- アクセストークン・ペアリングコードの形 ----------

def normalize(key: str) -> str:
    """照合の前の直し。rcd_ で始まる物はそのまま。手で打つ物は大文字にし、ハイフン・空白を除き、O→0・I/L→1"""
    k = (key or "").strip()
    if k.startswith("rcd_"):
        return k
    k = re.sub(r"[\s\-]", "", k).upper()
    return k.translate(str.maketrans({"O": "0", "I": "1", "L": "1"}))


def key_hash(key: str) -> str:
    return hashlib.sha256(("rc1:" + normalize(key)).encode()).hexdigest()


def new_device_key() -> str:
    return "rcd_" + secrets.token_urlsafe(32)


def new_typable_key() -> str:
    return "".join(secrets.choice(CROCKFORD) for _ in range(TYPABLE_LEN))


def group(key: str) -> str:
    """手で打つペアリングコードを 4 字ずつハイフンでつなぐ（見せる時だけ）"""
    k = normalize(key)
    return "-".join(k[i:i + 4] for i in range(0, len(k), 4))


def _new_id(kind: str) -> str:
    return kind[0] + "_" + secrets.token_hex(3)


# ---------- 要求の見分け ----------

def _headers(scope) -> dict[bytes, bytes]:
    h: dict[bytes, bytes] = {}
    for k, v in scope.get("headers") or []:
        h.setdefault(k.lower(), v)
    return h


def _hostport(raw: str, scheme: str) -> str:
    """Host・Origin の「名前:番号」を小文字にし、番号が無ければ scheme の既定（http 80・https 443）を付ける"""
    u = urllib.parse.urlsplit("//" + raw.strip())
    try:
        port = u.port
    except ValueError:
        return ""
    host = (u.hostname or "").lower()
    return f"{host}:{port or (443 if scheme == 'https' else 80)}" if host else ""


def origin_mismatch(scope) -> str:
    """Origin の見出しが付いていて、要求の Host（Tailscale serve を通ったときは X-Forwarded-Host も）と合わなければ、その Origin を返す。
    合うか、Origin が無ければ空。別のサイトのページが、ブラウザに付いた cookie や Mac の中の扱いを使って口を呼ぶ道（CSRF・WebSocket の乗っ取り）を断つ。
    Tailscale serve は Host を元のまま（<Mac>.<tailnet>.ts.net）渡し、X-Forwarded-Host にも同じ名前を付ける（2026-12-01 に確かめた）。
    アプリ（URLSession）は Origin を付けず、アプリの中で開いたページは同じオリジンなので、どちらも通る（2026-12-05 提出前レビュー）"""
    h = _headers(scope)
    origin = h.get(b"origin", b"").decode("latin-1").strip()
    if not origin:
        return ""
    u = urllib.parse.urlsplit(origin)
    if u.scheme not in ("http", "https") or not u.hostname:
        return origin or "null"
    want = _hostport(origin.split("://", 1)[1], u.scheme)
    have = {_hostport(h.get(k, b"").decode("latin-1"), u.scheme) for k in (b"host", b"x-forwarded-host") if h.get(k)}
    return "" if want and want in have else origin


def rebinding(scope) -> bool:
    """転送の見出しが無い（Tailscale serve を通っていない）のに、Host が 127.0.0.1・localhost でない要求か。サーバは 127.0.0.1 でしか待ち受けず、
    Tailscale serve は必ず転送の見出しを付けるので、これは名前を 127.0.0.1 に向け直したページ（DNS リバインディング）から。
    照合しない設定（open）でも断る（2026-12-05 提出前レビュー）"""
    host = ""
    for k, v in scope.get("headers") or []:
        k = k.lower()
        if k in _FORWARD or k.startswith(b"tailscale-"):
            return False
        if k == b"host":
            host = v.decode("latin-1")
    return bool(host) and _hostport(host, "http").rsplit(":", 1)[0].strip("[]") not in _LOOPBACK


def is_local(scope) -> bool:
    """Mac の中から届いた要求か。Tailscale serve は X-Forwarded-For（送り元で置き換える）と Tailscale-* を付けて
    127.0.0.1 に渡す（2026-12-01 に確かめた）ので、それらが 1 つでもあれば外から。
    127.0.0.1 から届いても、ブラウザが出した要求（Origin が付く・Sec-Fetch-Site が none 以外）と、Host が 127.0.0.1・localhost でない要求
    （名前を 127.0.0.1 に向け直した DNS リバインディング）は中からと見なさない。Mac のブラウザで開いた別のサイトのページが、アクセストークンなしで
    口（ターミナルの中継の WebSocket・/api/term/send・画面ロックの解除など）を呼べた（2026-12-05 提出前レビュー）。Mac の中のスクリプト
    （curl・フック・常駐）はこれらの見出しを付けないので、今までどおり中から"""
    host = ""
    for k, v in scope.get("headers") or []:
        k = k.lower()
        if k in _FORWARD or k.startswith(b"tailscale-") or k == b"origin":
            return False
        if k == b"sec-fetch-site" and v.strip().lower() != b"none":
            return False
        if k == b"host":
            host = v.decode("latin-1")
    if host and _hostport(host, "http").rsplit(":", 1)[0].strip("[]") not in _LOOPBACK:
        return False
    client = scope.get("client")
    return bool(client) and client[0] in _LOOPBACK


def client_ip(scope) -> str:
    h = _headers(scope)
    xff = h.get(b"x-forwarded-for", b"").decode("latin-1").split(",")[-1].strip()
    if xff:
        return xff
    client = scope.get("client")
    return client[0] if client else ""


def presented_key(scope) -> str:
    """要求に付いたアクセストークンかペアリングコード（見出しが先、無ければ cookie）"""
    h = _headers(scope)
    a = h.get(b"authorization", b"").decode("latin-1").strip()
    if a[:7].lower() == "bearer ":
        return a[7:].strip()
    for part in h.get(b"cookie", b"").decode("latin-1").split(";"):
        name, _, val = part.strip().partition("=")
        if name == COOKIE and val:
            return urllib.parse.unquote(val)
    return ""


def app_version(scope) -> str:
    return _headers(scope).get(b"x-rc-app", b"").decode("latin-1")[:40]


def user_agent(scope) -> str:
    return _headers(scope).get(b"user-agent", b"").decode("latin-1")[:120]


# ---------- 置き場（auth.json） ----------

class Store:
    """auth.json の読み書き。readonly=True（ターミナルの中継）は書かない"""

    def __init__(self, path: Path, readonly: bool = False, trust_local: bool = True):
        self.path = Path(path)
        self.readonly = readonly
        self.trust_local = trust_local   # False: Mac の中の要求も照合する（試しのサーバにシミュレータからつなぐ時だけ）
        self._lock = threading.RLock()
        self._mtime = None
        self._data: dict = {"version": 1, "mode": "open", "keys": []}
        self._by_hash: dict[str, dict] = {}
        self._touch: dict[str, dict] = {}       # id → {last_seen, app, ip}（まとめて書き出す）
        self._flushed = time.time()
        self._fails: dict[str, deque] = {}
        self._blocked: dict[str, float] = {}
        self.unauth: dict[tuple, dict] = {}     # (ip, ua, app) → {count, first, last, paths}
        self._reload(force=True)

    # 読む
    def _read_file(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {"version": 1, "mode": "open", "keys": []}
        except (OSError, ValueError) as e:
            # 読めない auth.json で照合を外すと、誰でも通る。required として扱い、中身が直るまで外の要求を断る
            print(f"[auth] auth.json が読めません（外からの要求を断ります）: {e}", flush=True)
            return {"version": 1, "mode": "required", "keys": [], "broken": True}
        if not isinstance(d, dict):
            return {"version": 1, "mode": "required", "keys": [], "broken": True}
        d.setdefault("keys", [])
        if d.get("mode") not in ("open", "required"):
            d["mode"] = "required"
        return d

    def _reload(self, force: bool = False) -> None:
        try:
            m = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            m = None
        if not force and m == self._mtime:
            return
        with self._lock:
            self._mtime = m
            self._data = self._read_file()
            self._by_hash = {k["hash"]: k for k in self._data["keys"] if isinstance(k, dict) and k.get("hash")}

    @property
    def exists(self) -> bool:
        return self.path.exists()

    @property
    def mode(self) -> str:
        self._reload()
        return self._data.get("mode", "open")

    def lookup(self, key: str) -> dict | None:
        """アクセストークン・ペアリングコードに当たる項目（期限切れの pair は無い物とする）"""
        if not key or len(key) > 200:
            return None
        self._reload()
        e = self._by_hash.get(key_hash(key))
        if not e:
            return None
        exp = e.get("expires_ts")
        if exp and time.time() > exp:
            return None
        return e

    # 書く（ロックを取り、ファイルから読み直して当てる）
    def _mutate(self, fn):
        if self.readonly:
            raise RuntimeError("この Store は読むだけです")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lockf = self.path.with_name(self.path.name + ".lock")
            with open(lockf, "a") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                try:
                    d = self._read_file()
                    if d.get("broken"):
                        raise RuntimeError("auth.json が壊れています。直してから操作してください")
                    self._apply_touch(d)
                    result = fn(d)
                    now = time.time()
                    d["keys"] = [k for k in d["keys"] if not (k.get("expires_ts") and now > k["expires_ts"])]
                    tmp = self.path.with_name(self.path.name + ".tmp")
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w") as f:
                        json.dump(d, f, ensure_ascii=False, indent=1)
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, self.path)
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)
            self._reload(force=True)
            return result

    def _apply_touch(self, d: dict) -> None:
        if not self._touch:
            return
        by_id = {k.get("id"): k for k in d["keys"]}
        for kid, t in self._touch.items():
            if kid in by_id:
                by_id[kid].update({k: v for k, v in t.items() if v})
        self._touch = {}
        self._flushed = time.time()

    def ensure(self, mode: str = "open", origin: str = "existing") -> bool:
        """auth.json が無ければ作る（作ったら True）。
        origin: "existing"（サーバが起動の時に作った = アクセストークンの仕組みより前から使っている Mac。open で始まる）か
                "install"（導入のスクリプトが作った。required で始まる）。使える機能の既定がこれで変わる（server.py の _features）"""
        if self.exists or self.readonly:
            return False
        def fn(d):
            d["mode"] = mode
            d["origin"] = origin
        self._mutate(fn)
        return True

    @property
    def origin(self) -> str:
        self._reload()
        return self._data.get("origin", "existing")

    def set_mode(self, mode: str) -> None:
        if mode not in ("open", "required"):
            raise ValueError("mode は open か required")
        def fn(d):
            d["mode"] = mode
        self._mutate(fn)

    def issue(self, kind: str, label: str = "", device_id: str = "", via: dict | None = None,
              app: str = "", ip: str = "", ttl: int | None = None) -> tuple[str, dict]:
        """アクセストークンかペアリングコードを作る。返すのは（値、項目）。値そのものは置かない"""
        if kind not in KINDS:
            raise ValueError(kind)
        key = new_device_key() if kind in ("device", "web") else new_typable_key()
        now = time.time()
        entry = {"id": _new_id(kind), "kind": kind, "hash": key_hash(key), "label": (label or "")[:60],
                 "created_at": now_iso(now), "last_seen": "", "app": app, "ip": ip}
        if device_id:
            entry["device_id"] = device_id[:80]
        if kind == "pair":
            ttl = ttl or PAIR_TTL
        if ttl:
            entry["expires_ts"] = now + ttl
            entry["expires_at"] = now_iso(now + ttl)

        def retire(k: dict) -> None:
            # すぐには消さない。新しいアクセストークンの返りを受け取れなかった時に、古い物でやり直せるよう GRACE 秒残す
            k["expires_ts"] = min(k.get("expires_ts") or now + GRACE, now + GRACE)
            k["expires_at"] = now_iso(k["expires_ts"])
            k["retired"] = True

        def fn(d):
            keys = d["keys"]
            if via:
                cur = next((k for k in keys if k.get("id") == via.get("id")), None)
                if via.get("kind") == "pair":
                    # QR のペアリングコードは 1 回きり。使った端末（device_id）だけが PAIR_RETRY 秒の間やり直せる
                    who = device_id[:80] if device_id else entry["id"]
                    if cur is None or (cur.get("used_by") and cur["used_by"] != who):
                        raise PermissionError("この QR のペアリングコードは使用済みです")
                    if not cur.get("used_by"):
                        cur["used_by"] = who
                        cur["expires_ts"] = min(cur.get("expires_ts") or now + PAIR_RETRY, now + PAIR_RETRY)
                        cur["expires_at"] = now_iso(cur["expires_ts"])
                elif cur is not None and via.get("kind") == kind and not cur.get("retired"):
                    retire(cur)   # 同じ種類のアクセストークンで呼んだ = アクセストークンを新しくする（端末のアクセストークンで enroll など）
            if device_id and kind == "device":
                for k in keys:
                    if k.get("kind") == "device" and k.get("device_id") == device_id[:80] and not k.get("retired"):
                        retire(k)   # 再インストール・再接続で、同じ端末の前のアクセストークンを外す
            if kind == "web":
                webs = sorted((k for k in keys if k.get("kind") == "web"),
                              key=lambda k: k.get("last_seen") or k.get("created_at") or "")
                drop = {k["id"] for k in webs[:max(0, len(webs) - WEB_CAP + 1)]}
                keys[:] = [k for k in keys if k.get("id") not in drop]
            keys.append(entry)
        self._mutate(fn)
        return key, entry

    def revoke(self, kid: str) -> bool:
        def fn(d):
            n = len(d["keys"])
            d["keys"] = [k for k in d["keys"] if k.get("id") != kid]
            return len(d["keys"]) != n
        return self._mutate(fn)

    def touch(self, entry: dict, app: str, ip: str) -> None:
        """最後の時刻・アプリのバージョン・送り元を覚える（TOUCH_FLUSH 秒ごとにまとめて書く）"""
        if self.readonly:
            return
        with self._lock:
            self._touch[entry["id"]] = {"last_seen": now_iso(), "app": app or entry.get("app", ""), "ip": ip}
            due = time.time() - self._flushed > TOUCH_FLUSH
        if due:
            try:
                self._mutate(lambda d: None)
            except Exception as e:
                print(f"[auth] 最後の時刻の書き出しに失敗: {e!r}", flush=True)

    def devices(self) -> list[dict]:
        self._reload()
        out = []
        for k in self._data["keys"]:
            if k.get("expires_ts") and time.time() > k["expires_ts"]:
                continue
            t = self._touch.get(k.get("id"), {})
            out.append({"id": k.get("id"), "kind": k.get("kind"), "label": k.get("label", ""),
                        "app": t.get("app") or k.get("app", ""), "created_at": k.get("created_at", ""),
                        "last_seen": t.get("last_seen") or k.get("last_seen", ""),
                        "expires_at": k.get("expires_at")})
        return out

    # 失敗の数え方
    def blocked(self, ip: str) -> int:
        until = self._blocked.get(ip, 0)
        left = int(until - time.time())
        return left if left > 0 else 0

    def failed(self, ip: str) -> None:
        q = self._fails.setdefault(ip, deque())
        now = time.time()
        q.append(now)
        while q and now - q[0] > FAIL_WINDOW:
            q.popleft()
        if len(q) >= FAIL_LIMIT:
            self._blocked[ip] = now + BLOCK_SECS
            q.clear()
            print(f"[auth] {ip} から違うアクセストークンかペアリングコードが続いたので {BLOCK_SECS} 秒断ります", flush=True)

    def note_unauth(self, scope, path: str) -> None:
        """open の間に、アクセストークンの付いていない要求を送り元・バージョンごとに数える（required に切り替えてよいかの判断に使う）"""
        k = (client_ip(scope), user_agent(scope)[:60], app_version(scope))
        now = time.time()
        r = self.unauth.get(k)
        if r is None:
            if len(self.unauth) > 200:
                self.unauth.pop(min(self.unauth, key=lambda x: self.unauth[x]["last"]))
            r = self.unauth[k] = {"count": 0, "first": now, "last": 0.0, "paths": []}
            print(f"[auth] アクセストークンの付いていない要求: ip={k[0]} app={k[2] or '-'} ua={k[1]!r} path={path}", flush=True)
        r["count"] += 1
        r["last"] = now
        if path not in r["paths"] and len(r["paths"]) < 8:
            r["paths"].append(path)

    def unauth_summary(self, within: int = 86400) -> list[dict]:
        now = time.time()
        return [{"ip": k[0], "ua": k[1], "app": k[2], "count": r["count"], "first": now_iso(r["first"]),
                 "last": now_iso(r["last"]), "paths": r["paths"]}
                for k, r in sorted(self.unauth.items(), key=lambda x: -x[1]["last"]) if now - r["last"] < within]


# ---------- 照合（ASGI のミドルウェア。HTTP と WebSocket の両方） ----------

def decide(store: Store, scope, pages=PAGE_PATHS) -> dict:
    """要求を通すか。返す dict: ok（通す）・status・code・detail・entry・local・set_cookie（open の間のブラウザ）"""
    path = scope.get("path", "")
    ctx = {"ok": True, "local": False, "entry": None, "kind": "", "id": ""}
    if rebinding(scope):
        return {**ctx, "ok": False, "status": 421, "code": "auth_host",
                "detail": "この名前では受け付けません"}
    bad_origin = origin_mismatch(scope)
    if bad_origin:
        return {**ctx, "ok": False, "status": 403, "code": "auth_origin",
                "detail": "別のサイトからの要求は受け付けません"}
    local = is_local(scope) and store.trust_local
    if path in PUBLIC_EXACT or path.startswith(PUBLIC_PREFIX):
        ctx["public"] = True
        if not local:
            key = presented_key(scope)
            e = store.lookup(key) if key else None
            if e:
                ctx.update(entry=e, kind=e["kind"], id=e["id"])
        else:
            ctx.update(local=True, kind="local", id="local")
        return ctx
    if local:
        ctx.update(local=True, kind="local", id="local")
        return ctx
    ip = client_ip(scope)
    mode = store.mode
    key = presented_key(scope)
    e = store.lookup(key) if key else None
    # 失敗の数えと 429 は required の時だけ。正しいアクセストークンの要求は止めない（同じ送り元に古い cookie のブラウザがあっても、
    # アプリの要求は通す）。open の間は照合しないので、古いアクセストークンを持つアプリも止めない
    if e is None and mode == "required":
        left = store.blocked(ip)
        if left:
            return {**ctx, "ok": False, "status": 429, "code": "auth_rate_limited", "retry_after": left,
                    "detail": "違うアクセストークンかペアリングコードが続いたので、しばらく受け付けません"}
        if key:
            store.failed(ip)
    if e is not None:
        if e["kind"] in ("pair", "fixed") and path not in PAIR_PATHS:
            if mode == "open":
                store.note_unauth(scope, path)
                return ctx
            return {**ctx, "ok": False, "status": 403, "code": "auth_pair_only",
                    "detail": "このペアリングコードは、接続するときにだけ使えます。アプリで接続し直してください"}
        store.touch(e, app_version(scope), ip)
        ctx.update(entry=e, kind=e["kind"], id=e["id"])
        return ctx
    if mode == "open":
        store.note_unauth(scope, path)
        if (scope.get("type") == "http" and scope.get("method") == "GET" and path in pages
                and not store.readonly):
            ctx["set_cookie"] = True
        return ctx
    status_code = "auth_invalid" if key else "auth_missing"
    detail = "アクセストークンかペアリングコードが違います" if key else "アクセストークンが要ります"
    return {**ctx, "ok": False, "status": 401, "code": status_code, "detail": detail}


def safe_next(nxt: str) -> str:
    """ログインの後の飛び先は、このサーバの中のパスだけ（//evil・/\\evil・https:… は / にする）"""
    nxt = nxt or "/"
    if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt or any(ord(c) < 32 for c in nxt):
        return "/"
    u = urllib.parse.urlsplit(nxt)
    return nxt if not u.scheme and not u.netloc else "/"


def cookie_header(key: str) -> bytes:
    return (f"{COOKIE}={key}; Path=/; Max-Age={COOKIE_MAX_AGE}; HttpOnly; Secure; SameSite=Lax").encode()


class AuthMiddleware:
    """すべての要求（HTTP・WebSocket・静的ファイル・拡張の口）の前に照合する"""

    def __init__(self, app, store: Store, pages=PAGE_PATHS):
        self.app = app
        self.store = store
        self.pages = pages   # open の間に、ブラウザのアクセストークンを cookie で渡すページ（ブラウザ用の画面が無ければ空）

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        ctx = decide(self.store, scope, self.pages)
        scope.setdefault("state", {})["rc_auth"] = ctx
        if ctx["ok"]:
            if not ctx.get("set_cookie"):
                return await self.app(scope, receive, send)
            # open の間にアクセストークンなしでページを開いたブラウザへ、ブラウザのアクセストークンを cookie で渡す（dist-api.md 4 章の 3）
            try:
                key, entry = self.store.issue("web", label=user_agent(scope)[:60], ip=client_ip(scope))
                print(f"[auth] ブラウザにアクセストークンを渡しました {entry['id']} ({entry['label']})", flush=True)
            except Exception as e:
                print(f"[auth] ブラウザのアクセストークンを作れませんでした: {e!r}", flush=True)
                return await self.app(scope, receive, send)

            async def send_with_cookie(msg):
                if msg["type"] == "http.response.start":
                    msg = {**msg, "headers": list(msg.get("headers") or []) + [(b"set-cookie", cookie_header(key))]}
                await send(msg)
            return await self.app(scope, receive, send_with_cookie)
        if scope["type"] == "websocket":
            # 受ける前に閉じる（uvicorn は手渡しの応答を 403 にする）
            await send({"type": "websocket.close", "code": 4401 if ctx["status"] == 401 else 4403})
            return
        path = scope.get("path", "")
        h = _headers(scope)
        wants_page = (scope.get("method") == "GET" and not path.startswith("/api/")
                      and b"text/html" in h.get(b"accept", b""))
        if ctx["status"] == 401 and wants_page:
            nxt = urllib.parse.quote(path + (("?" + scope["query_string"].decode("latin-1")) if scope.get("query_string") else ""), safe="")
            await send({"type": "http.response.start", "status": 303,
                        "headers": [(b"location", f"/auth/login?next={nxt}".encode()), (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": b""})
            return
        body = json.dumps({"detail": ctx["detail"], "code": ctx["code"],
                           **({"retry_after": ctx["retry_after"]} if ctx.get("retry_after") else {})},
                          ensure_ascii=False).encode()
        headers = [(b"content-type", b"application/json; charset=utf-8"), (b"cache-control", b"no-store")]
        if ctx["status"] == 401:
            headers.append((b"www-authenticate", b'Bearer realm="remote-code"'))
        if ctx.get("retry_after"):
            headers.append((b"retry-after", str(ctx["retry_after"]).encode()))
        await send({"type": "http.response.start", "status": ctx["status"], "headers": headers})
        await send({"type": "http.response.body", "body": body})


# ---------- 接続先の URL と Mac の名前（QR に入れる） ----------

def public_url(config: dict) -> str:
    """アプリがつなぐ URL。config の public_url が先。無ければ Tailscale の名前（https://<名前>.<tailnet>.ts.net）"""
    if config.get("public_url"):
        return str(config["public_url"]).rstrip("/")
    import shutil
    import subprocess
    for b in (shutil.which("tailscale"), "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
              "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale"):
        if not b or not Path(b).exists():
            continue
        try:
            # App の本体は TERM が無いと GUI を起こそうとして何も返さない（launchd から起動したサーバ。scripts/netdiag.py の TS_CLI）
            r = subprocess.run([b, "status", "--json"], capture_output=True, text=True, timeout=10,
                               env={**os.environ, "TERM": os.environ.get("TERM") or "dumb"})
            name = (json.loads(r.stdout).get("Self") or {}).get("DNSName", "").rstrip(".")
            if name:
                return "https://" + name
        except Exception:
            continue
    return ""


def mac_name() -> str:
    import subprocess
    try:
        return subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def pair_payload(key: str, url: str, name: str) -> str:
    q = urllib.parse.urlencode({"v": "1", "url": url, "key": normalize(key), "name": name}, quote_via=urllib.parse.quote)
    return "remotecode://pair?" + q


# ---------- 口（server.py から register で載せる） ----------

LOGIN_PAGE = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Remote Code にログイン</title>
<style>body{{font:16px -apple-system,system-ui,sans-serif;margin:0;padding:24px;max-width:420px;margin:auto;color:#222}}
@media (prefers-color-scheme:dark){{body{{background:#111;color:#eee}}input{{background:#222;color:#eee;border-color:#555}}}}
h1{{font-size:20px}}p{{line-height:1.6}}input{{width:100%;box-sizing:border-box;font:16px ui-monospace,monospace;padding:12px 10px;
border:1px solid #bbb;border-radius:8px;letter-spacing:.3px}}button{{margin-top:16px;width:100%;padding:12px;font-size:17px;
border:0;border-radius:8px;background:{accent};color:#fff}}.err{{color:#d33}}</style></head><body>
<h1>Remote Code にログイン</h1>
<p>アプリの「設定」→「別の端末をつなぐ」に出る 24 字のペアリングコードを入れてください。</p>
{error}
<form method="post" action="/auth/login"><input type="hidden" name="next" value="{next}">
<input name="key" autocomplete="one-time-code" autocapitalize="characters" spellcheck="false"
 placeholder="XXXX-XXXX-XXXX-XXXX-XXXX-XXXX" required>
<button type="submit">ログイン</button></form></body></html>"""


def register(app, store: Store, config: dict, features=None, accent: str = "#2f6fed") -> None:
    """アクセストークンとペアリングコードの口を載せる（dist-api.md 3 章）。features は /api/features の中身を返す関数"""
    from fastapi.responses import HTMLResponse, RedirectResponse
    import html as htmllib

    def ctx_of(request: Request) -> dict:
        return request.scope.get("state", {}).get("rc_auth") or {}

    @app.get("/api/hello")
    def auth_hello():
        return {"service": "remote-code", "api": API_VERSION, "auth": store.mode}

    @app.get("/api/auth/check")
    def auth_check(request: Request):
        c = ctx_of(request)
        e = c.get("entry") or {}
        return {"ok": bool(c.get("local") or e), "id": c.get("id") or None, "kind": c.get("kind") or None,
                "label": e.get("label", ""), "auth": store.mode}

    @app.post("/api/auth/enroll")
    def auth_enroll(req: Enroll, request: Request):
        c = ctx_of(request)
        e = c.get("entry")
        if not e and not c.get("local") and store.mode != "open":
            raise HTTPException(401, "ペアリングコードが要ります")
        try:
            key, entry = store.issue("device", label=req.label or "iPhone", device_id=req.device_id, via=e,
                                     app=app_version(request.scope), ip=client_ip(request.scope))
        except PermissionError as err:
            raise HTTPException(401, str(err))
        print(f"[auth] 端末のアクセストークンを出しました {entry['id']} ({entry['label']}) 元={c.get('kind') or 'なし'}", flush=True)
        return {"key": key, "id": entry["id"], "label": entry["label"], "auth": store.mode}

    def _need_device(request: Request) -> dict:
        c = ctx_of(request)
        if not (c.get("local") or (c.get("entry") and c["entry"]["kind"] in ("device", "web"))):
            raise HTTPException(403, "この操作は、つないだ端末か Mac の中からだけできます")
        return c

    @app.post("/api/auth/pair")
    def auth_pair(request: Request):
        _need_device(request)
        key, entry = store.issue("pair", label="QR")
        h = _headers(request.scope)
        host = h.get(b"x-forwarded-host", b"").decode("latin-1")
        url = public_url(config) or (f"https://{host}" if host else "")
        name = mac_name()
        return {"key": group(key), "expires_at": entry["expires_at"], "url": url, "name": name,
                "qr": pair_payload(key, url, name)}

    @app.get("/api/auth/devices")
    def auth_devices(request: Request):
        c = _need_device(request)
        return {"devices": [{**d, "current": d["id"] == c.get("id")} for d in store.devices()
                            if d["kind"] in ("device", "web", "fixed")], "auth": store.mode}

    @app.post("/api/auth/devices/revoke")
    def auth_revoke(req: Revoke, request: Request):
        _need_device(request)
        if not store.revoke(req.id):
            raise HTTPException(404, "その端末はありません")
        print(f"[auth] 外しました {req.id}", flush=True)
        return {"ok": True}

    @app.get("/api/auth/status")
    def auth_status(request: Request):
        """required に切り替えてよいかを見る（Mac の中からだけ）。アクセストークンの付いていない要求の送り元・バージョン・数"""
        if not ctx_of(request).get("local"):
            raise HTTPException(403, "Mac の中からだけ")
        return {"mode": store.mode, "file": str(store.path), "devices": store.devices(),
                "unauth_24h": store.unauth_summary()}

    @app.get("/auth/login", response_class=HTMLResponse)
    def auth_login_page(next: str = "/"):
        nxt = safe_next(next)
        return HTMLResponse(LOGIN_PAGE.format(accent=accent, error="", next=htmllib.escape(nxt)), headers={"Cache-Control": "no-store"})

    @app.post("/auth/login")
    async def auth_login(request: Request):
        form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace")[:2000])
        nxt = safe_next((form.get("next") or ["/"])[0])
        ip = client_ip(request.scope)
        if store.blocked(ip):
            return HTMLResponse(LOGIN_PAGE.format(accent=accent, error='<p class="err">しばらく待ってから入れてください。</p>',
                                                  next=htmllib.escape(nxt)), status_code=429)
        e = store.lookup((form.get("key") or [""])[0])
        if e and e["kind"] not in ("pair", "fixed"):
            e = None   # ここで受けるのは手で打つペアリングコード（QR・手入力）だけ
        if not e:
            store.failed(ip)
            return HTMLResponse(LOGIN_PAGE.format(accent=accent, error='<p class="err">ペアリングコードが違います。</p>', next=htmllib.escape(nxt)),
                                status_code=401, headers={"Cache-Control": "no-store"})
        try:
            key, entry = store.issue("web", label=user_agent(request.scope)[:60], via=e, ip=ip)
        except PermissionError:
            return HTMLResponse(LOGIN_PAGE.format(accent=accent, error='<p class="err">このペアリングコードは使用済みです。</p>',
                                                  next=htmllib.escape(nxt)), status_code=401)
        r = RedirectResponse(nxt, status_code=303)
        r.headers.append("set-cookie", cookie_header(key).decode())
        print(f"[auth] ブラウザがログインしました {entry['id']} ({entry['label']})", flush=True)
        return r

    if features is not None:
        @app.get("/api/features")
        def api_features(request: Request):
            c = ctx_of(request)
            return {"api": API_VERSION, "min_api": MIN_API, **features(),
                    "auth": {"mode": store.mode, "id": c.get("id") or None, "kind": c.get("kind") or None}}
