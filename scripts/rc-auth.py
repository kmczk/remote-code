#!/usr/bin/env python3
"""ペアリングコードとアクセストークン（rc_auth.py）を Mac の中から操作する。サーバの再起動は要らない（サーバは auth.json の変更を読み直す）。

  python3 scripts/rc-auth.py status              # mode・アクセストークンの一覧・アクセストークンの付いていない要求（サーバが動いていれば）
  python3 scripts/rc-auth.py init                # 導入のスクリプト用: auth.json を required・origin install で作る（あれば何もしない）
  python3 scripts/rc-auth.py mode required       # 照合を始める（open に戻すのも同じ）
  python3 scripts/rc-auth.py pair                # 別の端末をつなぐ QR（24 時間・1 回きり）を出す
  python3 scripts/rc-auth.py fixed --label 審査   # 手入力のペアリングコード（何回でも使える。審査のデモ用）を出す
  python3 scripts/rc-auth.py revoke d_3f9a1c     # アクセストークン・ペアリングコードを外す

ペアリングコード・アクセストークンそのものは、作った時に 1 回だけ出す（auth.json にはハッシュだけを置く）。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
import rc_auth  # noqa: E402


def _config() -> dict:
    try:
        return json.loads((BASE / "config.json").read_text())
    except (OSError, ValueError):
        return {}


def _server_status(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/auth/status", timeout=5) as r:
            return json.loads(r.read())
    except Exception:
        return None


def _show_qr(payload: str) -> None:
    q = shutil.which("qrencode") or next((p for p in ("/opt/homebrew/bin/qrencode", "/usr/local/bin/qrencode")
                                          if Path(p).exists()), None)
    if q:
        subprocess.run([q, "-t", "ANSIUTF8", "-m", "2", payload])
    else:
        print("（qrencode が無いので QR の絵は出せません。下の文字を QR にしてください）")


def main() -> int:
    ap = argparse.ArgumentParser(description="Remote Code のペアリングコードとアクセストークン")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    i = sub.add_parser("init")
    i.add_argument("--mode", choices=["open", "required"], default="required")
    m = sub.add_parser("mode")
    m.add_argument("mode", choices=["open", "required"])
    p = sub.add_parser("pair")
    p.add_argument("--json", action="store_true", help="結果を JSON で出す（導入のスクリプト用）")
    f = sub.add_parser("fixed")
    f.add_argument("--label", default="手入力")
    r = sub.add_parser("revoke")
    r.add_argument("id")
    a = ap.parse_args()

    cfg = _config()
    store = rc_auth.Store(BASE / "auth.json")
    if a.cmd == "status":
        st = _server_status(int(cfg.get("port", 8787)))
        print(f"mode: {store.mode}（{store.path}）")
        for d in store.devices():
            print(f"  {d['id']:10} {d['kind']:7} {d['label'][:30]:30} app={d['app'] or '-':14} 最後={d['last_seen'] or '-'}"
                  + (f" 期限={d['expires_at']}" if d.get("expires_at") else ""))
        if st is None:
            print("サーバに聞けませんでした（アクセストークンの付いていない要求の数はサーバが起動している時だけ出ます）")
        else:
            un = st.get("unauth_24h") or []
            print(f"アクセストークンの付いていない要求（24 時間）: {len(un)} 種類")
            for u in un:
                print(f"  {u['ip']:16} app={u['app'] or '-':14} {u['count']:5} 回 最後={u['last']} ua={u['ua'][:40]!r}")
        return 0
    if a.cmd == "init":
        made = store.ensure(a.mode, origin="install")
        print(f"auth.json を作りました（{a.mode}）" if made else f"auth.json はもうあります（{store.mode}）")
        return 0
    if a.cmd == "mode":
        store.ensure("open")
        store.set_mode(a.mode)
        print(f"mode を {a.mode} にしました（サーバは数秒で読み直します）")
        return 0
    if a.cmd == "pair":
        store.ensure("open")
        key, entry = store.issue("pair", label="QR")
        url = rc_auth.public_url(cfg)
        name = rc_auth.mac_name()
        payload = rc_auth.pair_payload(key, url, name)
        if a.json:
            print(json.dumps({"key": rc_auth.group(key), "url": url, "name": name, "qr": payload,
                              "expires_at": entry["expires_at"], "id": entry["id"]}, ensure_ascii=False))
            return 0
        _show_qr(payload)
        print(f"接続先: {url or '（Tailscale の名前が取れません）'}")
        print(f"ペアリングコード: {rc_auth.group(key)}（{entry['expires_at']} まで・1 回きり）")
        print(payload)
        return 0
    if a.cmd == "fixed":
        store.ensure("open")
        key, entry = store.issue("fixed", label=a.label)
        print(f"ペアリングコード: {rc_auth.group(key)}（id {entry['id']}。外すときは revoke {entry['id']}）")
        return 0
    if a.cmd == "revoke":
        print("外しました" if store.revoke(a.id) else "その id はありません")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
