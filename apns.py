"""Remote Code iOS への通知（APNs）。server.py の push_send から、Web Push と同じ中身を送る。

リリースの計画の
「サーバから APNs で送る」の部分。

- 鍵: Apple Developer の Keys で作った APNs の鍵（.p8）。リポジトリの外に置き（権限 600）、パスと鍵の ID・チームの ID を
  config.json の apns_key_path・apns_key_id・apns_team_id に書く。鍵の中身は署名を作るときにだけ読み、表示もログもしない
- 送り先: アプリが通知の許可を取ったときに送ってくる端末のトークン（server.py の /api/push/apns/register が .apns-devices.json に持つ）
- 通信: APNs は HTTP/2 だけを受けるので、macOS の curl（nghttp2 入り）で送る。署名の JWT はコマンドの引数に出さず、
  curl の設定を標準入力から渡す
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
from pathlib import Path

HOSTS = {"production": "https://api.push.apple.com", "sandbox": "https://api.sandbox.push.apple.com"}
# 端末のトークンが使えなくなった印（これが返った端末は登録から消す）
DEAD_REASONS = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"}
_JWT = {"token": "", "at": 0.0, "kid": ""}


def key_path(cfg: dict) -> Path:
    return Path(os.path.expanduser(cfg.get("apns_key_path") or ""))


def direct_ready(cfg: dict) -> bool:
    """鍵・鍵の ID・チームの ID・送り先のアプリ（topic）がそろっているか（この Mac から Apple に直に送れるか）。中身は読まない"""
    p = key_path(cfg)
    return bool(cfg.get("apns_key_id") and cfg.get("apns_team_id") and cfg.get("apns_topic")
                and str(p) not in ("", ".") and p.is_file())


def relay_url(cfg: dict) -> str:
    """通知の中継（工程表 4-4。Cloudflare Workers）の URL。配った Mac は Apple の鍵を持たず、ここに頼む"""
    u = str(cfg.get("push_relay") or "").strip().rstrip("/")
    # https だけ。手元の試しの 127.0.0.1 だけ http を許す
    return u if re.match(r"(https://[A-Za-z0-9.-]+|http://127\.0\.0\.1)(:\d+)?(/[\w./-]*)?$", u) else ""


def ready(cfg: dict) -> bool:
    """通知を送れる形か（直に送れる・中継を使える、のどちらか）"""
    return direct_ready(cfg) or bool(relay_url(cfg))


RELAY_KEY = re.compile(r"rcr_[A-Za-z0-9_-]{20,80}")


def send_relay(cfg: dict, relay_key: str, body: dict, timeout: int = 15) -> tuple[int, str]:
    """中継に頼んで 1 台に送る。(HTTP の状態コード, 理由) を返す。中継は送る鍵から端末を引く（この Mac は端末のトークンを渡さない）。
    鍵は Authorization の見出しにだけ置き、ログに出さない"""
    import urllib.error
    import urllib.request
    url = relay_url(cfg)
    if not url or not RELAY_KEY.fullmatch(relay_key or ""):
        return 0, "relay: 未設定"
    data = json.dumps({"body": body, "collapse_id": body.get("collapse") or body.get("tag") or "",
                       "push_type": "alert", "priority": 10}, ensure_ascii=True).encode()
    req = urllib.request.Request(url + "/v1/send", data=data, method="POST",
                                 headers={"authorization": "Bearer " + relay_key, "content-type": "application/json",
                                          "user-agent": "remote-code-server"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read().decode() or "{}")
        except ValueError:
            j = {}
        return e.code, str(j.get("reason") or j.get("error") or "")[:100]
    except Exception as e:  # 接続できない・時間切れ
        return 0, f"relay: {type(e).__name__}"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def jwt(cfg: dict, now: float | None = None) -> str:
    """APNs の認証の JWT（ES256）。Apple は 20〜60 分ごとの作り直しを求めるので 45 分使い回す
    （60 分を超えると ExpiredProviderToken、20 分未満で作り直すと TooManyProviderTokenUpdates）"""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    now = time.time() if now is None else now
    if _JWT["token"] and _JWT["kid"] == cfg["apns_key_id"] and now - _JWT["at"] < 45 * 60:
        return _JWT["token"]
    head = _b64(json.dumps({"alg": "ES256", "kid": cfg["apns_key_id"]}, separators=(",", ":")).encode())
    claims = _b64(json.dumps({"iss": cfg["apns_team_id"], "iat": int(now)}, separators=(",", ":")).encode())
    key = serialization.load_pem_private_key(key_path(cfg).read_bytes(), password=None)
    r, s = decode_dss_signature(key.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
    token = f"{head}.{claims}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    _JWT.update(token=token, at=now, kid=cfg["apns_key_id"])
    return token


def body_for(payload: dict, app_name: str) -> dict:
    """Web Push の中身（title・body・url・tag）を APNs の形にする。url の open=term:<会話> は、通知を押したときに開く会話"""
    url = payload.get("url", "/") or "/"
    m = re.search(r"open=term:([^&#]+)", url)
    tag = (payload.get("tag") or "remotecode")[:64]
    session = m.group(1) if m else ""
    # 会話の通知は会話ごとに 1 件にまとめる。まとめと置き換えの鍵（thread-id・apns-collapse-id）を会話の名前にすると、
    # 同じ会話の新しい通知が古いものを置き換え、アプリは会話を開いたときにこの鍵で届いた通知を消せる
    # （2026-11-14 通知の作り直し。端末の通知の識別子は apns-collapse-id になる）
    key = f"term-{session}"[:64] if session else tag
    # 題は会話の題、副題は種類（端末ごとに「 · Mac の名前」を足す。send_all）。種類の無い通知（Mac のダイアログ・試し）は題のまま（iOS 343）
    kind, conv = (payload.get("kind") or "")[:20], (payload.get("conv") or "")[:120]
    alert = {"title": (conv if kind and conv else payload.get("title")) or app_name, "body": payload.get("body", "")}
    if kind and conv:
        alert["subtitle"] = kind
    aps = {"alert": alert, "sound": "default", "thread-id": key}
    if payload.get("category") in ("RC_PERM", "RC_REPLY"):   # 長押しのボタン（許可・拒否・会話を開く／返信・会話を開く。iOS 344・345）
        aps["category"] = payload["category"]
    if payload.get("urgent"):   # 承認待ちは集中モードの間も出す（iOS 346。アプリに time-sensitive の許可があるときだけ効く）
        aps["interruption-level"] = "time-sensitive"
    if isinstance(payload.get("badge"), int):   # 未読の会話の数（アイコンの数字。iOS の合格条件 331）
        aps["badge"] = payload["badge"]
    out = {"aps": aps, "url": url, "tag": tag, "session": session, "collapse": key}
    if kind:
        out["kind"] = kind
    if payload.get("perm_sig"):   # 「許可」「拒否」を、通知で見せた箱と同じ箱にだけ効かせる（/api/term/permission。344）
        out["perm_sig"] = str(payload["perm_sig"])[:32]
    return out


def for_device(body: dict, d: dict) -> dict:
    """端末ごとの中身: その端末が登録したときの Mac の URL（押したときに切り替える先）と、副題の「 · Mac の名前」（343）"""
    one = {**body, "mac": d["mac"]} if d.get("mac") else body
    sub = body["aps"].get("alert", {}).get("subtitle")
    if sub and d.get("mac_name"):
        one = {**one, "aps": {**body["aps"], "alert": {**body["aps"]["alert"], "subtitle": f"{sub} · {d['mac_name']}"}}}
    return one


def send_one(cfg: dict, token: str, env: str, body: dict, auth: str, timeout: int = 15) -> tuple[int, str]:
    """1 台に送る。(HTTP の状態コード, Apple の理由) を返す。200 なら理由は空"""
    host = HOSTS.get(env, HOSTS["production"])
    tag = body.get("tag", "remotecode")
    cmd = ["/usr/bin/curl", "--http2", "-sS", "-m", str(timeout), "-K", "-",
           "-H", f"apns-topic: {cfg['apns_topic']}", "-H", "apns-push-type: alert", "-H", "apns-priority: 10",
           "-H", f"apns-collapse-id: {body.get('collapse') or tag}", "-H", "content-type: application/json",
           "--data-binary", json.dumps(body, ensure_ascii=True),
           "-o", "-", "-w", "\n%{http_code}", f"{host}/3/device/{token}"]
    # 認証の JWT は引数（ps に出る）でなく、curl の設定として標準入力から渡す
    conf = f'header = "authorization: bearer {auth}"\n'
    try:
        r = subprocess.run(cmd, input=conf, capture_output=True, text=True, timeout=timeout + 5)
    except subprocess.TimeoutExpired:
        return 0, "timeout"
    out = r.stdout.rsplit("\n", 1)
    code = int(out[-1]) if out and out[-1].strip().isdigit() else 0
    reason = ""
    if code != 200:
        try:
            reason = json.loads(out[0]).get("reason", "") if len(out) > 1 and out[0].strip() else ""
        except ValueError:
            reason = out[0][:100] if len(out) > 1 else ""
        if not reason and r.returncode:
            reason = (r.stderr or "").strip()[:100]
    return code, reason


def send_all(cfg: dict, devices: dict, payload: dict) -> dict:
    """登録済みの全端末に送る。{"sent", "dead": [消すトークン], "errors": [...]}"""
    if not devices:
        return {"sent": 0, "dead": [], "errors": []}
    if not ready(cfg):
        return {"sent": 0, "dead": [], "errors": ["APNs の鍵が未設定（config.json の apns_*）"]}
    body = body_for(payload, cfg.get("app_name", "Remote Code"))
    return _send_each(cfg, devices, lambda d: for_device(body, d))


def _route(cfg: dict, d: dict) -> str:
    """その端末への送り方: 中継の鍵があり中継の URL があれば relay、この Mac に鍵があれば direct、どちらも無ければ空"""
    if d.get("relay_key") and relay_url(cfg):
        return "relay"
    return "direct" if direct_ready(cfg) else ""


def _send_each(cfg: dict, devices: dict, body_of) -> dict:
    """端末ごとに送り方を選んで送る。{"sent", "dead": [消すトークン], "errors": [...]}"""
    sent, dead, errors = 0, [], []
    auth = None
    for token, d in devices.items():
        d = d or {}
        one = body_of(d)
        route = _route(cfg, d)
        if route == "relay":
            code, reason = send_relay(cfg, d["relay_key"], one)
            # 401 は中継に鍵の登録が無い（アプリが登録し直すまで送れない）。410 は端末が消えた
            if code in (401, 410):
                dead.append(token)
                continue
        elif route == "direct":
            if auth is None:
                try:
                    auth = jwt(cfg)
                except Exception as e:  # 鍵の形式が違うなど。中身は出さない
                    errors.append(f"JWT を作れません: {type(e).__name__}")
                    auth = ""
            if not auth:
                continue
            code, reason = send_one(cfg, token, d.get("env", "production"), one, auth)
        else:
            errors.append("送り方がありません（中継の鍵も、この Mac の鍵もありません）")
            continue
        if code == 200:
            sent += 1
        elif code == 410 or reason in DEAD_REASONS:
            dead.append(token)
        else:
            errors.append(f"{code}: {reason}"[:200])
            if reason in ("ExpiredProviderToken", "InvalidProviderToken"):
                _JWT.update(token="", at=0.0)   # 次の送信で作り直す
    return {"sent": sent, "dead": dead, "errors": errors}


def send_badge(cfg: dict, devices: dict, n: int) -> dict:
    """アイコンの数字だけを付け直す（音も文も出さない。未読が減ったとき。iOS の合格条件 331）。{"sent", "dead", "errors"}"""
    if not devices or not ready(cfg):
        return {"sent": 0, "dead": [], "errors": []}
    body = {"aps": {"badge": int(n)}, "tag": "badge"}
    return _send_each(cfg, devices, lambda d: body)

