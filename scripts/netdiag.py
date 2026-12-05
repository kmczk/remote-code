#!/usr/bin/env python3
"""接続診断。

Remote Code がスマホから使えないとき、どの段で止まっているかを段ごとに見る:
  1. Mac の Wi-Fi（en0 のアドレス・既定の経路・ゲートウェイに ping）
  2. インターネット（Apple の確認用ページに HTTPS）と名前の引き（api.anthropic.com）
  3. Tailscale（Mac が tailnet にいるか・iPhone への道が直接か中継か・最後の握手からの秒）
  4. Remote Code のサーバ（ローカルと tailnet の名前の両方）
  5. Claude の会話（tmux の会話の数）
2026-11-14 の切断は、インターネットには届いていた（テザリング）のに iPhone への Tailscale の道が無かった。
「インターネットに届くか」だけでは見えないので、Tailscale の iPhone への道も記録する。
2026-11-20 の切断は、Tailscale の表示は iPhone がオンラインのまま、Mac から送っても iPhone の返事が無かった（握手なし・受信 0）。
表示だけでは見えないので、tailscale ping の応答も見る。

使い方:
  python3 scripts/netdiag.py record     1 回観測して netlog/YYYY-MM-DD.jsonl に 1 行足す（launchd の com.remotecode.netlog が 30 秒ごと）
  python3 scripts/netdiag.py show       いまの段ごとの判定と、直近 24 時間の切断を表示（bin/rc-diag）
  サーバの /api/diag は同じ判定を JSON で返す（iOS アプリのホームの「接続診断」）
標準ライブラリだけで書く（launchd の素の /usr/bin/python3 で動かすため）
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
LOGDIR = BASE / "netlog"
KEEP_DAYS = 14
# Tailscale の CLI。Homebrew の入口があればそれ、無ければ App の本体。本体は環境変数 TERM が無いと GUI を起こそうとして
# 「The Tailscale GUI failed to start: …（Tailscale.CLIError error 3.）」だけを返す。launchd から起動したサーバと記録（netlog）には
# TERM が無く、開発に使っている Mac では 2026-11-27 から Tailscale を 1 回も読めていなかった（
# netlog と同じ設定の一時的な launchd のジョブで、TERM=dumb を付けると 0.1 秒で返るのを確かめた）。呼ぶときは _ts_env() を渡す
TS_CLI = next((x for x in ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale") if os.path.exists(x)),
              "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
TMUX = next((x for x in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux") if os.path.exists(x)), "tmux")   # サーバの launchd の PATH に無いため
PING_EVERY = 300   # 記録（30 秒ごと）の中で iPhone に ping を打つ間隔。通信が無い間だけ打つ（電池のため 30 秒ごとには打たない）
PING_STATE = BASE / "netlog" / ".ping"   # 最後に ping を打った時刻
MIN_BAD_ROWS = 2   # 30 秒ごとの記録で 2 回続けて悪いときだけ切断に数える（1 回だけの時間切れは数えない。2026-12-04 の 13:21 の 1 行が 24 時間出続けた）
HANDSHAKE_STALE = 180   # iPhone との最後の握手がこれより古ければ「道が無い」とみなす（WireGuard は通信中 2 分ごとに握手し直す）


def _cfg() -> dict:
    try:
        return json.loads((BASE / "config.json").read_text())
    except Exception:
        return {}


def _ts_env() -> dict:
    """Tailscale の CLI に渡す環境。TERM が無ければ dumb を足す（TS_CLI の説明）"""
    return {**os.environ, "TERM": os.environ.get("TERM") or "dumb"}


def _run(cmd: list[str], timeout: float = 6, env: dict | None = None) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return r.stdout
    except Exception:
        return ""


def _http(url: str, timeout: float = 4) -> tuple[bool, int, str]:
    """(届いたか, ミリ秒, 誤りの種類)。誤りの種類は名前・接続・時間切れ・HTTP の番号"""
    t0 = time.time()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "netdiag"}), timeout=timeout) as r:
            r.read(256)
            return 200 <= r.status < 500, int((time.time() - t0) * 1000), ""
    except urllib.error.HTTPError as e:   # 4xx は届いている（API の 404・401 など）
        return e.code < 500, int((time.time() - t0) * 1000), f"HTTP {e.code}"
    except Exception as e:
        s = str(e)
        kind = ("名前が引けない" if "nodename" in s or "Name or service" in s or "getaddrinfo" in s
                else "時間切れ" if "timed out" in s.lower() else "つながらない")
        return False, int((time.time() - t0) * 1000), kind


def _parse_ts(s: str) -> float | None:
    if not s or s.startswith("0001"):
        return None
    try:
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _ping(name: str) -> tuple[bool, int | None]:
    """tailscale ping を 2 回まで。1 回でも返事があれば (True, ミリ秒)"""
    out = _run([TS_CLI, "ping", "--c", "2", "--timeout", "4s", name], 12, env=_ts_env())
    for l in out.splitlines():
        if l.startswith("pong from"):
            try:
                return True, int(float(l.rsplit(" in ", 1)[1].rstrip("ms")))
            except Exception:
                return True, None
    return False, None


def _ping_due() -> bool:
    try:
        return time.time() - PING_STATE.stat().st_mtime >= PING_EVERY
    except Exception:
        return True


def probe(ping: str = "always") -> dict:
    """1 回の観測。値はそのまま記録に残す（後から段ごとに読み直す）。
    ping: "always" = iPhone に必ず ping を打つ（show・/api/diag）。"idle" = 握手が古い間だけ PING_EVERY 秒おきに打つ（record）"""
    now = time.time()
    p: dict = {"ts": _dt.datetime.now().isoformat(timespec="seconds")}
    # 1. Wi-Fi・経路
    route = _run(["route", "-n", "get", "default"], 3)
    p["gw"] = next((l.split()[-1] for l in route.splitlines() if "gateway:" in l), "")
    p["if"] = next((l.split()[-1] for l in route.splitlines() if "interface:" in l), "")
    # アドレスは既定の経路の口から読む（Mac mini は Wi-Fi が en1 で、en0 だけを見ると空だった。2026-12-04）
    p["ip"] = _run(["ipconfig", "getifaddr", p["if"] or "en0"], 3).strip()
    p["gw_ok"] = bool(p["gw"]) and " 0.0% packet loss" in _run(["ping", "-c", "1", "-t", "2", p["gw"]], 4) if p["gw"] else False
    # 2. インターネットと名前の引き
    p["net_ok"], p["net_ms"], p["net_err"] = _http("https://www.apple.com/library/test/success.html")
    try:
        socket.getaddrinfo("api.anthropic.com", 443)
        p["dns_ok"] = True
    except Exception:
        p["dns_ok"] = False
    # 3. Tailscale
    try:
        st = json.loads(_run([TS_CLI, "status", "--json"], 6, env=_ts_env()) or "{}")
    except Exception:
        st = {}
    p["ts_state"] = st.get("BackendState", "")
    p["ts_online"] = bool((st.get("Self") or {}).get("Online"))
    phones = [x for x in (st.get("Peer") or {}).values() if x.get("OS") == "iOS"]
    ph = max(phones, key=lambda x: _parse_ts(x.get("LastHandshake", "")) or 0) if phones else {}
    hs = _parse_ts(ph.get("LastHandshake", "")) if ph else None
    p["phone"] = (ph.get("DNSName") or ph.get("HostName") or "").split(".")[0]
    p["phone_ip"] = ((ph.get("TailscaleIPs") or [""])[0]) if ph else ""
    p["phone_online"] = bool(ph.get("Online"))
    p["phone_direct"] = ph.get("CurAddr", "") if ph else ""
    p["phone_relay"] = ph.get("Relay", "") if ph else ""
    p["phone_hs_age"] = int(now - hs) if hs else None
    p["phone_rx"] = ph.get("RxBytes", 0) if ph else 0
    p["phone_tx"] = ph.get("TxBytes", 0) if ph else 0
    # iPhone が返事をするか。Tailscale の表示がオンラインでも、送ったものが届かないことがある（2026-11-20）。
    # 握手が新しい間は通信できているので打たない
    if p["phone"] and p["phone_online"] and p["ts_online"]:
        fresh = p["phone_hs_age"] is not None and p["phone_hs_age"] < HANDSHAKE_STALE
        if ping == "always" or (not fresh and _ping_due()):
            p["phone_ping_ok"], p["phone_ping_ms"] = _ping(p["phone_ip"] or p["phone"])
            if ping != "always":
                try:
                    PING_STATE.parent.mkdir(exist_ok=True)
                    PING_STATE.write_text(p["ts"])
                except Exception:
                    pass
    # 4. サーバ
    port = _cfg().get("port", 8787)
    p["srv_ok"], p["srv_ms"], _ = _http(f"http://127.0.0.1:{port}/api/status", 4)
    host = (st.get("Self") or {}).get("DNSName", "").rstrip(".")
    if host:
        p["srv_ts_ok"], p["srv_ts_ms"], p["srv_ts_err"] = _http(f"https://{host}/api/status", 5)
    # 5. Claude の会話（tmux の会話の数）
    p["tmux_sessions"] = len([l for l in _run([TMUX, "ls"], 3).splitlines() if l.strip()])
    return p


def stages(p: dict) -> list[dict]:
    """段ごとの判定。ok は True / False / None（判定できない・関係ない）"""
    ph_path = ("直接" if p.get("phone_direct") else f"中継（{p.get('phone_relay')}）" if p.get("phone_relay") else "なし")
    age = p.get("phone_hs_age")
    # iPhone への道は「iPhone が Tailscale に接続しているか（Online）」と「ping に返事をするか」で見る。握手は通信があるときしか起きないので、
    # アプリを使っていない間は古くなる（握手の古さで数えると、ふだんの晩でも切断が並んだ。レビュー 138 の気づき）。握手の古さは詳しい文にだけ出す
    dead = bool(p.get("phone_online")) and p.get("phone_ping_ok") is False   # 表示はオンラインなのに返事が無い（2026-11-20）
    phone_ok = bool(p.get("phone_online")) and not dead
    pong = f"・応答 {p.get('phone_ping_ms')} ms" if p.get("phone_ping_ok") and p.get("phone_ping_ms") is not None else ""
    return [
        {"key": "wifi", "label": "Mac のネットワーク", "ok": bool(p.get("ip") or p.get("gw")),
         "detail": f"{p.get('if') or 'なし'} {p.get('ip') or '-'}・ゲートウェイ {p.get('gw') or 'なし'}{'（応答あり）' if p.get('gw_ok') else '（応答なし）' if p.get('gw') else ''}"
                   + ("・テザリングと見られる" if str(p.get("gw", "")).startswith("192.0.0.") or str(p.get("gw", "")).startswith("172.20.10.") else "")},
        {"key": "internet", "label": "インターネット", "ok": bool(p.get("net_ok")),
         "detail": f"{p.get('net_ms')} ms" if p.get("net_ok") else (p.get("net_err") or "届かない")},
        {"key": "dns", "label": "名前の引き（api.anthropic.com）", "ok": bool(p.get("dns_ok")), "detail": ""},
        {"key": "tailscale", "label": "Tailscale（Mac）", "ok": bool(p.get("ts_online")) and p.get("ts_state") == "Running",
         "detail": p.get("ts_state") or "読めない"},
        {"key": "phone", "label": f"iPhone への道（{p.get('phone') or 'iPhone'}）", "ok": phone_ok if p.get("phone") else None,
         "detail": "切断（Tailscale の表示はオンライン・Mac からの ping に応答なし）。iPhone の Tailscale をオフにしてからオンに" if dead
                   else ((f"{ph_path}・最後の通信 {age} 秒前" if age is not None and age < HANDSHAKE_STALE else f"{ph_path}・しばらく通信なし") + pong)
                   if p.get("phone_online") else ("iPhone が Tailscale に未接続" if p.get("phone") else "iPhone が tailnet にいない")},
        {"key": "server", "label": "Remote Code のサーバ", "ok": bool(p.get("srv_ok")),
         "detail": (f"Mac の中 {p.get('srv_ms')} ms" + (f"・tailnet の名前 {p.get('srv_ts_ms')} ms" if p.get("srv_ts_ok") else f"・tailnet の名前 {p.get('srv_ts_err') or '届かない'}" if "srv_ts_ok" in p else ""))},
        {"key": "claude", "label": "Claude の会話", "ok": (p.get("tmux_sessions") or 0) > 0, "detail": f"tmux の会話 {p.get('tmux_sessions') or 0} 個"},
    ]


def _lines(since: float) -> list[dict]:
    out = []
    for f in sorted(LOGDIR.glob("*.jsonl"))[-3:]:
        for l in f.read_text().splitlines():
            try:
                d = json.loads(l)
            except Exception:
                continue
            t = _dt.datetime.fromisoformat(d["ts"]).timestamp()
            if t >= since:
                d["_t"] = t
                out.append(d)
    return out


def outages(hours: float = 24) -> list[dict]:
    """直近の切断。Mac がインターネットに届かなかった間・Mac が Tailscale から外れた間・iPhone が Tailscale に未接続だった間・
    iPhone が ping に応答しなかった間（Tailscale の表示はオンライン）。どれも MIN_BAD_ROWS 回続いたときだけ数える。
    ongoing は、まだ続いている切断（to が None）。アプリは続いている物と、直った物（解消済み）を分けて出す"""
    rows = _lines(time.time() - hours * 3600)
    res = []
    for key, label, bad in (
        ("internet", "Mac がインターネットに届かない", lambda d: not d.get("net_ok")),
        ("tailscale", "Mac が Tailscale から外れている", lambda d: bool(d.get("ts_state")) and not d.get("ts_online")),   # 状態が読めなかった行（ts_state が空）は数えない
        ("phone", "iPhone が Tailscale に未接続", lambda d: bool(d.get("phone")) and not d.get("phone_online")),
    ):
        start, n = None, 0
        for d in rows:
            if bad(d):
                start = start or d["_t"]
                n += 1
            elif start:
                if n >= MIN_BAD_ROWS:
                    res.append({"what": label, "key": key, "from": start, "to": d["_t"]})
                start, n = None, 0
        if start and n >= MIN_BAD_ROWS:
            res.append({"what": label, "key": key, "from": start, "to": None})
    # iPhone が応答なし: ping が 2 回続けて無応答なら、1 回目の時刻から切断に数える（1 回だけの無応答は数えない）。
    # 終わりは、ping の応答・新しい握手・表示がオフライン（上の「未接続」の側で数える）のどれかを見た行
    start = None
    fails = 0
    for d in rows:
        age = d.get("phone_hs_age")
        if d.get("phone_ping_ok") is False and d.get("phone_online"):   # ping は 5 分おきなので、2 回続けてで数える（MIN_BAD_ROWS と同じ数）
            fails += 1
            start = start or d["_t"]
        elif d.get("phone_ping_ok") or (age is not None and age < HANDSHAKE_STALE) or not d.get("phone_online"):
            if start and fails >= 2:
                res.append({"what": "iPhone が応答なし（Tailscale の表示はオンライン）", "key": "phone_dead", "from": start, "to": d["_t"]})
            start = None
            fails = 0
    if start and fails >= 2:
        res.append({"what": "iPhone が応答なし（Tailscale の表示はオンライン）", "key": "phone_dead", "from": start, "to": None})
    for o in res:
        o["ongoing"] = o["to"] is None
        o["minutes"] = round(((o["to"] or time.time()) - o["from"]) / 60, 1)
        o["from_s"] = _dt.datetime.fromtimestamp(o["from"]).strftime("%m/%d %H:%M")
        o["to_s"] = _dt.datetime.fromtimestamp(o["to"]).strftime("%H:%M") if o["to"] else "続いている"
    return sorted(res, key=lambda o: o["from"], reverse=True)


def record() -> None:
    LOGDIR.mkdir(exist_ok=True)
    p = probe(ping="idle")
    with open(LOGDIR / f"{_dt.date.today().isoformat()}.jsonl", "a") as f:
        f.write(json.dumps(p, ensure_ascii=False) + "\n")
    cutoff = time.time() - KEEP_DAYS * 86400
    for f in LOGDIR.glob("*.jsonl"):
        if f.stat().st_mtime < cutoff:
            f.unlink(missing_ok=True)


def report(p: dict | None = None) -> dict:
    p = p or probe()
    return {"probe": p, "stages": stages(p), "outages": outages(24)}


def show() -> None:
    r = report()
    print(f"接続診断 {r['probe']['ts']}")
    for s in r["stages"]:
        mark = "OK" if s["ok"] else "--" if s["ok"] is None else "NG"
        print(f"  [{mark}] {s['label']}: {s['detail']}")
    print("直近 24 時間の切断:" if r["outages"] else "直近 24 時間の切断: なし（記録がある範囲）")
    for o in r["outages"][:10]:
        print(f"  {o['from_s']}〜{o['to_s']}（{o['minutes']} 分） {o['what']}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "record":
        try:
            record()
        except Exception as e:   # 記録の失敗は 1 時間に 1 回まで通知（無人ジョブの決まり）
            mark = BASE / ".netlog-failed"
            if not mark.exists() or time.time() - mark.stat().st_mtime > 3600:
                mark.write_text(str(e)[:300])
                try:
                    body = json.dumps({"title": "接続診断の記録が失敗", "body": str(e)[:200], "tag": "netlog"}).encode()
                    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{_cfg().get('port', 8787)}/api/push/send",
                                           data=body, headers={"Content-Type": "application/json"}), timeout=5)
                except Exception:
                    pass
            raise
    elif cmd == "json":
        print(json.dumps(report(), ensure_ascii=False, indent=1))
    else:
        show()
