#!/usr/bin/env python3
"""アクセストークン（rc_auth.py）の試験。標準のモジュールだけで動く（python3 test_auth.py）。

ミドルウェアは、偽の ASGI の要求で呼ぶ。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import urllib.parse
from pathlib import Path

import rc_auth

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("ok  " if cond else "NG  ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def scope(path="/api/status", method="GET", local=False, key=None, cookie=None, typ="http", accept="", ip="100.64.0.5",
          app_ver=""):
    h = []
    if not local:
        h += [(b"x-forwarded-for", ip.encode()), (b"tailscale-headers-info", b"https://tailscale.com/s/serve-headers")]
    if key:
        h.append((b"authorization", f"Bearer {key}".encode()))
    if cookie:
        h.append((b"cookie", f"other=1; rc_auth={cookie}".encode()))
    if accept:
        h.append((b"accept", accept.encode()))
    if app_ver:
        h.append((b"x-rc-app", app_ver.encode()))
    return {"type": typ, "path": path, "method": method, "headers": h, "client": ("127.0.0.1", 50000),
            "query_string": b""}


def run_mw(store, sc, **mw):
    """ミドルウェアを通し、（返りの状態、見出し、本文、奥のアプリが呼ばれたか）を返す"""
    called = {"n": 0}
    sent = []

    async def inner(s, receive, send):
        called["n"] += 1
        if s["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"inner"})

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(msg):
        sent.append(msg)

    asyncio.run(rc_auth.AuthMiddleware(inner, store, **mw)(sc, receive, send))
    start = next((m for m in sent if m["type"] in ("http.response.start", "websocket.close")), {})
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start.get("status", start.get("code")), dict(start.get("headers") or []), body, called["n"] > 0


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "auth.json"
    store = rc_auth.Store(path)

    # 形
    k = rc_auth.new_typable_key()
    check("手で打つペアリングコードは 24 字", len(k) == 24 and all(c in rc_auth.CROCKFORD for c in k))
    check("グループ表示は 4 字ずつ", rc_auth.group(k).count("-") == 5)
    check("打ち間違いの直し（小文字・ハイフン・O/I/L）",
          rc_auth.key_hash("k7qf-2m9p-x3hd-8rtn-4vwc-zb6a") == rc_auth.key_hash("K7QF2M9PX3HD8RTN4VWCZB6A")
          and rc_auth.key_hash("0111") == rc_auth.key_hash("oil1"))
    dk = rc_auth.new_device_key()
    check("端末のアクセストークンは rcd_ で始まり直さない", dk.startswith("rcd_") and rc_auth.normalize(dk) == dk)

    # 見分け
    check("見出しの無い 127.0.0.1 は Mac の中", rc_auth.is_local(scope(local=True)))
    check("Tailscale の見出しがあれば外", not rc_auth.is_local(scope()))
    only_ts = {"type": "http", "path": "/", "headers": [(b"tailscale-user-login", b"x")], "client": ("127.0.0.1", 1)}
    check("Tailscale-* だけでも外", not rc_auth.is_local(only_ts))
    check("127.0.0.1 以外は外", not rc_auth.is_local({"type": "http", "headers": [], "client": ("100.64.0.9", 1)}))
    check("送り元は X-Forwarded-For", rc_auth.client_ip(scope(ip="100.64.0.7")) == "100.64.0.7")

    # Mac のブラウザで開いた別のサイトのページ（2026-12-05 提出前レビュー）
    def loc(*hdrs):
        return {"type": "http", "path": "/api/term/send", "method": "POST", "headers": list(hdrs), "client": ("127.0.0.1", 1),
                "query_string": b""}
    check("Host が 127.0.0.1 の curl は Mac の中", rc_auth.is_local(loc((b"host", b"127.0.0.1:8787"))))
    check("Host が localhost でも Mac の中", rc_auth.is_local(loc((b"host", b"localhost:8787"))))
    check("Host が [::1] でも Mac の中", rc_auth.is_local(loc((b"host", b"[::1]:8787"))))
    check("名前を 127.0.0.1 に向け直した要求（DNS リバインディング）は外",
          not rc_auth.is_local(loc((b"host", b"evil.example:8787"))))
    check("Origin の付いた要求（ブラウザの fetch・フォーム）は外",
          not rc_auth.is_local(loc((b"host", b"127.0.0.1:8787"), (b"origin", b"https://evil.example"))))
    check("Sec-Fetch-Site が cross-site なら外",
          not rc_auth.is_local(loc((b"host", b"127.0.0.1:8787"), (b"sec-fetch-site", b"cross-site"))))
    check("Sec-Fetch-Site が none（アドレス欄に打った）なら Mac の中",
          rc_auth.is_local(loc((b"host", b"127.0.0.1:8787"), (b"sec-fetch-site", b"none"))))
    check("Origin が無ければ突き合わせない", rc_auth.origin_mismatch(loc((b"host", b"127.0.0.1:8787"))) == "")
    check("同じオリジン（127.0.0.1:8787）は通す",
          rc_auth.origin_mismatch(loc((b"host", b"127.0.0.1:8787"), (b"origin", b"http://127.0.0.1:8787"))) == "")
    check("Tailscale serve を通った同じオリジンは通す（Host は ts.net の名前、番号なし）",
          rc_auth.origin_mismatch(loc((b"host", b"mac.tail0000.ts.net"), (b"x-forwarded-host", b"mac.tail0000.ts.net"),
                                      (b"origin", b"https://mac.tail0000.ts.net"))) == "")
    check("同じ tailnet のほかのホストからは断る",
          rc_auth.origin_mismatch(loc((b"host", b"mac.tail0000.ts.net"), (b"origin", b"https://other.tail0000.ts.net"))) != "")
    check("番号の違うオリジンは断る",
          rc_auth.origin_mismatch(loc((b"host", b"127.0.0.1:8787"), (b"origin", b"http://127.0.0.1:9999"))) != "")
    check("Origin: null（file:// やサンドボックスのページ）は断る",
          rc_auth.origin_mismatch(loc((b"host", b"127.0.0.1:8787"), (b"origin", b"null"))) != "")

    # auth.json が無い → open で作る
    check("auth.json が無ければ open で作る", store.ensure("open") and store.mode == "open")
    check("auth.json の権限は 600", oct(path.stat().st_mode & 0o777) == "0o600", oct(path.stat().st_mode & 0o777))

    # 別のサイトのページからの要求は、open の間も Mac の中の扱いでも 403（WebSocket も）
    evil = {"type": "http", "path": "/api/term/send", "method": "POST", "client": ("127.0.0.1", 1), "query_string": b"",
            "headers": [(b"host", b"127.0.0.1:8787"), (b"origin", b"https://evil.example"), (b"sec-fetch-site", b"cross-site")]}
    st, hd, body, called = run_mw(store, evil)
    check("別のサイトのページからの POST は 403 で中まで通さない", st == 403 and not called and b"auth_origin" in body, f"{st} {body[:80]!r}")
    rebind = {"type": "http", "path": "/api/term/send", "method": "POST", "client": ("127.0.0.1", 1), "query_string": b"",
              "headers": [(b"host", b"evil.example:8787")]}
    d = rc_auth.decide(store, rebind)
    check("DNS リバインディングの要求は、照合しない設定（open）でも 421 で断る", not d["ok"] and d.get("status") == 421 and not d.get("local"))
    check("Tailscale serve を通った要求（Host は ts.net）はリバインディングと見ない",
          not rc_auth.rebinding({"type": "http", "headers": [(b"host", b"mac.tail0000.ts.net"), (b"x-forwarded-for", b"100.64.0.5")],
                                 "client": ("127.0.0.1", 1)}))

    # open: アクセストークンなしでも通し、数える
    st, hd, body, called = run_mw(store, scope("/api/status", app_ver="0.2.42 (98)"))
    check("open: アクセストークンなしでも通す", called and st == 200)
    check("open: アクセストークンなしの要求を数える", any(u["app"] == "0.2.42 (98)" for u in store.unauth_summary()))
    st, hd, body, called = run_mw(store, scope("/", accept="text/html"))
    check("open: ページを開いたブラウザに cookie を渡す", called and b"set-cookie" in hd and hd[b"set-cookie"].startswith(b"rc_auth=rcd_"))
    web_key = urllib.parse.unquote(hd[b"set-cookie"].split(b";")[0].split(b"=", 1)[1].decode())
    check("渡した cookie は web のアクセストークンとして通る", (store.lookup(web_key) or {}).get("kind") == "web")
    st, hd, body, called = run_mw(store, scope("/", accept="text/html", cookie=web_key))
    check("open: cookie があれば渡し直さない", called and b"set-cookie" not in hd)
    n_web = sum(1 for k in store.devices() if k["kind"] == "web")
    st, hd, body, called = run_mw(store, scope("/", accept="text/html"), pages=frozenset())
    check("open: ブラウザ用の画面が無ければ（pages が空）cookie を渡さない",
          called and b"set-cookie" not in hd and sum(1 for k in store.devices() if k["kind"] == "web") == n_web)

    # enroll（open ではアクセストークンなしで呼べる）
    key1, e1 = store.issue("device", label="iPhone Duo", device_id="DEV-1")
    check("端末のアクセストークンを出す", key1.startswith("rcd_") and e1["kind"] == "device")
    key1b, e1b = store.issue("device", label="iPhone Duo", device_id="DEV-1")
    check("同じ device_id の前のアクセストークンは少しの間で外れる",
          0 < (store.lookup(key1) or {}).get("expires_ts", 0) - time.time() <= rc_auth.GRACE and store.lookup(key1b) is not None)
    raw = path.read_text()
    check("auth.json にアクセストークンそのものを置かない", key1b not in raw and web_key not in raw)

    # required
    store.set_mode("required")
    check("mode を required にできる", store.mode == "required")
    st, hd, body, called = run_mw(store, scope("/api/status"))
    check("required: アクセストークンなしは 401 auth_missing", st == 401 and not called and json.loads(body)["code"] == "auth_missing")
    check("required: 401 に WWW-Authenticate", b"www-authenticate" in hd)
    st, hd, body, called = run_mw(store, scope("/api/status", key="rcd_wrong"))
    check("required: 違うアクセストークンは 401 auth_invalid", st == 401 and json.loads(body)["code"] == "auth_invalid")
    st, hd, body, called = run_mw(store, scope("/api/status", key=key1b))
    check("required: 端末のアクセストークン（見出し）で通る", st == 200 and called)
    st, hd, body, called = run_mw(store, scope("/api/claude/upload/x.png", cookie=key1b))
    check("required: 端末のアクセストークン（cookie）で通る", st == 200 and called)
    st, hd, body, called = run_mw(store, scope("/api/status", local=True))
    check("required: Mac の中の要求はアクセストークンなしで通る", st == 200 and called)
    st, hd, body, called = run_mw(store, scope("/api/hello"))
    check("required: /api/hello はアクセストークンなしで呼べる", st == 200 and called)
    st, hd, body, called = run_mw(store, scope("/icon-180.png"))
    check("required: アイコンはアクセストークンなしで取れる", st == 200 and called)
    st, hd, body, called = run_mw(store, scope("/", accept="text/html"))
    check("required: アクセストークンなしでページを開くとログインへ", st == 303 and hd[b"location"].startswith(b"/auth/login"))
    st, hd, body, called = run_mw(store, scope("/app.js"))
    check("required: ページ以外の静的ファイルは 401", st == 401 and not called)
    st, hd, body, called = run_mw(store, scope("/ws", typ="websocket"))
    check("required: アクセストークンなしの WebSocket は受ける前に閉じる", st == 4401 and not called)
    st, hd, body, called = run_mw(store, scope("/ws", typ="websocket", key=key1b))
    check("required: アクセストークンつきの WebSocket は通る", called)

    # QR（pair）: enroll と check だけ。1 回きり
    pk, pe = store.issue("pair", label="QR")
    check("QR のペアリングコードは 24 時間の期限つき", pe.get("expires_ts", 0) - time.time() > 23 * 3600)
    st, hd, body, called = run_mw(store, scope("/api/status", key=rc_auth.group(pk)))
    check("QR のペアリングコードで enroll 以外は 403 auth_pair_only", st == 403 and json.loads(body)["code"] == "auth_pair_only")
    st, hd, body, called = run_mw(store, scope("/api/auth/enroll", method="POST", key=pk.lower()))
    check("QR のペアリングコード（小文字）で enroll に届く", st == 200 and called)
    via = store.lookup(pk)
    k2, e2 = store.issue("device", label="iPad", device_id="DEV-2", via=via)
    check("QR のペアリングコードを使うと、やり直しの間だけ残る", (store.lookup(pk) or {}).get("expires_ts", 1e18) - time.time() <= rc_auth.PAIR_RETRY)
    try:
        store.issue("device", label="iPad", device_id="DEV-3", via=store.lookup(pk))
        check("使った QR のペアリングコードで別の端末は断る", False)
    except PermissionError:
        check("使った QR のペアリングコードで別の端末は断る", True)
    k2b, e2b = store.issue("device", label="iPad", device_id="DEV-2", via=store.lookup(pk))
    check("同じ端末は返りを受け取れなかった時にやり直せる", store.lookup(k2b) is not None)
    check("やり直す前のアクセストークンは少しの間だけ残る", 0 < (store.lookup(k2) or {}).get("expires_ts", 0) - time.time() <= rc_auth.GRACE)
    k2 = k2b; e2 = e2b

    # 端末のアクセストークンで enroll（アクセストークンを新しくする）: 古い物は GRACE 秒だけ残る
    k3, e3 = store.issue("device", label="iPhone", device_id="DEV-9")
    k3n, _ = store.issue("device", label="iPhone", device_id="DEV-9", via=store.lookup(k3))
    check("アクセストークンを新しくしても古い物は少しの間使える", store.lookup(k3) is not None and store.lookup(k3n) is not None)
    w9, _ = store.issue("web", label="WKWebView")
    k9, _ = store.issue("device", label="iPhone", device_id="DEV-10", via=store.lookup(w9))
    check("ブラウザのアクセストークンで端末のアクセストークンをもらっても、ブラウザの物は残す", not store.lookup(w9).get("retired"))

    # 期限切れ
    pk2, pe2 = store.issue("pair", label="QR", ttl=1)
    time.sleep(1.2)
    check("期限の切れた QR のペアリングコードは通らない", store.lookup(pk2) is None)

    # fixed: 何回でも
    fk, fe = store.issue("fixed", label="審査")
    a1, _ = store.issue("device", label="審査 1", device_id="R1", via=store.lookup(fk))
    a2, _ = store.issue("device", label="審査 2", device_id="R2", via=store.lookup(fk))
    check("手入力のペアリングコードは何回でも使える", store.lookup(fk) is not None and store.lookup(a1) and store.lookup(a2))

    # 外す
    check("外すと通らない", store.revoke(e2["id"]) and store.lookup(k2) is None)
    check("外した後の要求は 401", run_mw(store, scope("/api/status", key=k2))[0] == 401)

    # open の間は、違うアクセストークンが続いても止めない
    store.set_mode("open")
    for i in range(rc_auth.FAIL_LIMIT + 2):
        run_mw(store, scope("/api/status", key=f"rcd_old{i}", ip="100.64.0.97"))
    check("open: 違うアクセストークンが続いても止めない", run_mw(store, scope("/api/status", key="rcd_old", ip="100.64.0.97"))[0] == 200)
    store.set_mode("required")

    # 失敗が続くと 429（正しいアクセストークンは止めない）
    for i in range(rc_auth.FAIL_LIMIT):
        run_mw(store, scope("/api/status", key=f"rcd_bad{i}", ip="100.64.0.99"))
    st, hd, body, called = run_mw(store, scope("/api/status", key="rcd_bad", ip="100.64.0.99"))
    check("違うアクセストークンが続いた送り元は 429", st == 429 and b"retry-after" in hd)
    st, hd, body, called = run_mw(store, scope("/api/status", ip="100.64.0.99"))
    check("止めた送り元はアクセストークンなしも 429", st == 429)
    st, hd, body, called = run_mw(store, scope("/api/status", key=key1b, ip="100.64.0.99"))
    check("止めた送り元でも正しいアクセストークンは通す", st == 200 and called)
    st, hd, body, called = run_mw(store, scope("/api/status", key=key1b, ip="100.64.0.98"))
    check("ほかの送り元は止めない", st == 200)

    # 別のプロセス（読むだけ）からの変更の読み直し
    ro = rc_auth.Store(path, readonly=True)
    check("読むだけの Store でも照合できる", ro.lookup(key1b) is not None and ro.mode == "required")
    store.set_mode("open")
    time.sleep(0.01)
    check("ほかのプロセスの mode の変更を読み直す", ro.mode == "open")
    st, hd, body, called = run_mw(ro, scope("/", accept="text/html"))
    check("読むだけの Store はブラウザに cookie を渡さない", called and b"set-cookie" not in hd)

    # 壊れた auth.json は required として扱う
    path.write_text("{broken")
    b = rc_auth.Store(path)
    check("壊れた auth.json は外の要求を断る", b.mode == "required" and run_mw(b, scope("/api/status"))[0] == 401)
    check("壊れた auth.json でも Mac の中は通す", run_mw(b, scope("/api/status", local=True))[0] == 200)

    # 試しのサーバ（trust_local=False）は Mac の中の要求も照合する
    strict = rc_auth.Store(tmp / "strict.json", trust_local=False)
    strict.ensure("required")
    check("trust_local=False: Mac の中でもアクセストークンなしは 401", run_mw(strict, scope("/api/status", local=True))[0] == 401)
    sk, _ = strict.issue("device", label="sim")
    check("trust_local=False: アクセストークンつきは通る", run_mw(strict, scope("/api/status", local=True, key=sk))[0] == 200)

    # ログインの後の飛び先
    check("飛び先: 中のパスはそのまま", rc_auth.safe_next("/?open=term:x") == "/?open=term:x")
    check("飛び先: 外へは / に", all(rc_auth.safe_next(t) == "/" for t in ("//evil.example", "/\\evil.example", "https://evil.example", "evil", "/a\nb")))

    # origin
    o1 = rc_auth.Store(tmp / "o1.json"); o1.ensure("open")
    o2 = rc_auth.Store(tmp / "o2.json"); o2.ensure("required", origin="install")
    check("サーバが作った auth.json は origin existing", o1.origin == "existing" and o2.origin == "install")

    # QR の中身
    q = rc_auth.pair_payload("k7qf-2m9p-x3hd-8rtn-4vwc-zb6a", "https://mac.tail0.ts.net", "MacBook Air")
    u = urllib.parse.urlparse(q)
    qs = urllib.parse.parse_qs(u.query)
    check("QR は remotecode://pair", u.scheme == "remotecode" and u.netloc == "pair")
    check("QR に url・key（ハイフンなし）・name", qs["url"] == ["https://mac.tail0.ts.net"]
          and qs["key"] == ["K7QF2M9PX3HD8RTN4VWCZB6A"] and qs["name"] == ["MacBook Air"] and qs["v"] == ["1"])

    print()
    print("全部通りました" if not FAILS else f"{len(FAILS)} 件落ちました: {FAILS}")
    raise SystemExit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
