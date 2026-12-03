# builtin/mactab.py — Remote Code の Mac タブ（iOS アプリ）の画面と入力の口。もとは拡張（extensions/mactab.py）。
# 配る Mac にも入れるので builtin に移した（工程表 4-11）。注入と画面の取り込みは補助プログラム（launchd ジョブ）が行い、
# ここは Unix ソケットとファイルで中継する。
#   補助プログラムの置き場と、ソケット・画面のファイルの置き場（_set_dir）:
#   - 配る Mac: helpers/Remote Code Control.app・Remote Code Screen.app（Developer ID で署名・公証）。ソケット等は mactab/（git の外）
#   - 本人の Mac: extensions/mactab/（開発用の証明書の .bin/*.app）。extensions/mactab があればそちらを使う（今の許可のまま動く）
#   許可（アクセシビリティ）の要る操作（メディアキー・OS のショートカット・焦点の部品・カーソルの下の部品）は、
#   補助プログラムが caps で持っていれば補助プログラムに頼む（配る Mac ではサーバ本体に許可を持たせない）。
#   持っていない古い補助プログラム（本人の Mac）では、今までどおりサーバ本体から呼ぶ。
#   GET  /api/ext/mactab/status  → ヘルパーの起動・アクセシビリティ許可の有無
#   POST /api/ext/mactab/input   {"events":[...]}  鍵盤ページの MacKeys イベントをまとめて受ける
#   POST /api/ext/mactab/prompt  → 許可のシステムダイアログを出す
# ページ本体は extensions/static/mactab/index.html（/ext/mactab/index.html）。
import json, os, socket, subprocess, threading, time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
HERE = BASE / "mactab"
SOCK = HERE / ".inject.sock"
FRAME = HERE / ".frame.jpg"
WANT = HERE / ".want"
MEDIA_BIN = HERE / ".bin" / "mac-media"


def _set_dir(config: dict) -> None:
    """ソケット・画面のファイルの置き場を決める。config の mactab_dir（BASE からの相対か絶対）、無ければ本人の Mac の
    extensions/mactab（あれば）、無ければ mactab/"""
    global HERE, SOCK, FRAME, WANT, MEDIA_BIN
    want = (config or {}).get("mactab_dir") or ""
    if want:
        d = Path(os.path.expanduser(want))
        HERE = d if d.is_absolute() else BASE / d
    elif (BASE / "extensions" / "mactab").is_dir():
        HERE = BASE / "extensions" / "mactab"
    else:
        HERE = BASE / "mactab"
    HERE.mkdir(parents=True, exist_ok=True)
    SOCK, FRAME, WANT = HERE / ".inject.sock", HERE / ".frame.jpg", HERE / ".want"
    MEDIA_BIN = HERE / ".bin" / "mac-media"


# 補助プログラムが持つ命令（status の caps）。古い補助プログラムには無い。10 秒だけ覚える
_caps = {"at": 0.0, "v": set()}


def _has(cap: str) -> bool:
    now = time.time()
    if now - _caps["at"] > 10:
        try:
            # 入力の接続で聞く。古い補助プログラム（本人の Mac）は接続を 1 本ずつしか受けないので、見張りの接続（_pcall）は
            # caps を持つ新しい補助プログラムのときだけ使う
            r = _call([{"t": "status"}]) or {}
            _caps["v"] = set(r.get("caps") or [])
        except Exception:
            _caps["v"] = set()
        _caps["at"] = now
    return cap in _caps["v"]
_lock = threading.Lock()
_conn = None
# 見張り（焦点・カーソルの下の部品・caps）の接続。入力の接続と分ける（補助プログラムが caps を持つときだけ使う）
_plock = threading.Lock()
_pconn = None

# トラックパッドのジェスチャー → Mac のショートカット（macOS 既定の割り当て）
VK = {"eisu": 102, "left": 123, "right": 124, "down": 125, "up": 126, "f11": 103, "launchpad": 131, "d": 2, "semicolon": 41, "minus": 27}
SWIPE = {"left": ("right", {"ctrl": True}), "right": ("left", {"ctrl": True}), "up": ("up", {"ctrl": True}), "down": ("down", {"ctrl": True})}


def _connect():
    global _conn
    if _conn is not None:
        return _conn
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2.0)
    s.connect(str(SOCK))
    _conn = s
    return s


def _call(cmds: list[dict], reply_last: bool = True):
    """コマンド列を送り、最後の返事を返す（接続が切れていたら1回つなぎ直す）"""
    global _conn
    data = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cmds).encode()
    with _lock:
        for attempt in (0, 1):
            try:
                s = _connect()
                s.sendall(data)
                last = None
                buf = b""
                for _ in cmds:
                    while b"\n" not in buf:
                        chunk = s.recv(65536)
                        if not chunk:
                            raise ConnectionError("closed")
                        buf += chunk
                    line, buf = buf.split(b"\n", 1)
                    last = json.loads(line)
                return last
            except (OSError, ConnectionError, ValueError) as e:
                try:
                    if _conn: _conn.close()
                except Exception:
                    pass
                _conn = None
                if attempt == 1:
                    raise


def _pcall(cmd: dict):
    """見張りの接続で 1 つ送って返事を返す（切れていたら 1 回つなぎ直す）"""
    global _pconn
    data = (json.dumps(cmd, ensure_ascii=False) + "\n").encode()
    with _plock:
        for attempt in (0, 1):
            try:
                if _pconn is None:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(2.0)
                    s.connect(str(SOCK))
                    _pconn = s
                _pconn.sendall(data)
                buf = b""
                while b"\n" not in buf:
                    chunk = _pconn.recv(65536)
                    if not chunk:
                        raise ConnectionError("closed")
                    buf += chunk
                return json.loads(buf.split(b"\n", 1)[0])
            except (OSError, ConnectionError, ValueError):
                try:
                    if _pconn: _pconn.close()
                except Exception:
                    pass
                _pconn = None
                if attempt == 1:
                    raise


_model_cache = None


def _model():
    """この Mac の機種（iOS 側がタブのアイコンをノート・mini 等に合わせる）。
    system_profiler は 1 秒ほどかかるので最初の 1 回だけ"""
    global _model_cache
    if _model_cache is None:
        name, ident = None, None
        try:
            r = subprocess.run(["sysctl", "-n", "hw.model"], capture_output=True, text=True, timeout=3)
            ident = (r.stdout or "").strip() or None
        except Exception:
            pass
        try:
            r = subprocess.run(["system_profiler", "SPHardwareDataType", "-json"], capture_output=True, text=True, timeout=15)
            hw = (json.loads(r.stdout or "{}").get("SPHardwareDataType") or [{}])[0]
            name = hw.get("machine_name") or None
            ident = hw.get("machine_model") or ident
        except Exception:
            pass
        _model_cache = {"name": name, "id": ident}
    return _model_cache


def _status():
    out = {"socket": SOCK.exists(), "helper": False, "trusted": False, "error": None, "model": _model()}
    if not SOCK.exists():
        out["error"] = "Mac タブの補助プログラムが動いていません（導入のスクリプトで入れ直してください）"
        return out
    try:
        r = _call([{"t": "status"}])
        out["helper"] = bool(r and r.get("ok"))
        out["caps"] = sorted(r.get("caps") or []) if r else []
        out["trusted"] = bool(r and r.get("trusted"))
        if out["helper"] and not out["trusted"]:
            out["error"] = "「Remote Code 操作」の許可がまだです（システム設定 → プライバシーとセキュリティ →「アクセシビリティ」（macOS 27 は「デバイスの制御とデータへのアクセス」）で入れる）"
    except Exception as e:
        out["error"] = f"ヘルパーに接続できない: {e}"
    # 画面ヘルパー: .frame.jpg が新しければ動いている（.want を touch して 2 秒待った結果で判断する）
    try:
        WANT.touch()
        age = time.time() - FRAME.stat().st_mtime if FRAME.exists() else None
        out["screen"] = {"frame": FRAME.exists(), "age": None if age is None else round(age, 1), "live": age is not None and age < 3}
    except Exception as e:
        out["screen"] = {"frame": False, "age": None, "live": False, "error": str(e)}
    return out


# 実物どおりの鍵盤の F キーの列は、fn を押していなければ実物と同じ働き。
# ヘルパーの CGEvent では F10 などの「キー」になってしまう。音量・明るさ・再生・前・次は実物のキーと同じメディアキーの出来事
# （NX systemDefined）を mactab/.bin/mac-media で送る（2026-11-09 に効かなかったのは送った直後にプロセスを終えていたため。
# 2026-11-10 に押す→離す→300ms 待つ形で音量が動き、F8 で Music が起動するのを確認）。Mission Control・Spotlight は System Events。
# F5（音声入力）・F6（集中モード）はメディアキーの番号が無く未対応で F キーのまま。fn 付きなら F キーとして送る
MEDIA = {
    122: 3,    # F1 明るさ下げ NX_KEYTYPE_BRIGHTNESS_DOWN
    120: 2,    # F2 明るさ上げ NX_KEYTYPE_BRIGHTNESS_UP
    98: 18,    # F7 前の曲 NX_KEYTYPE_PREVIOUS
    100: 16,   # F8 再生／一時停止 NX_KEYTYPE_PLAY
    101: 17,   # F9 次の曲 NX_KEYTYPE_NEXT
    109: 7,    # F10 消音 NX_KEYTYPE_MUTE
    103: 1,    # F11 音量下げ NX_KEYTYPE_SOUND_DOWN
    111: 0,    # F12 音量上げ NX_KEYTYPE_SOUND_UP
}
FN_ROW = {
    99: 'tell application "System Events" to key code 160',    # F3 Mission Control
    118: 'tell application "System Events" to keystroke space using command down',   # F4 Spotlight
}
# 補助プログラムに頼むときの同じ働き（key code と修飾キー。space は 49）
FN_ROW_KEYS = {99: (160, {}), 118: (49, {"meta": True})}
def _run_media(k: int, tag: str):
    def run():
        try:
            r = subprocess.run([str(MEDIA_BIN), str(k)], capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                with (HERE / "input.log").open("a") as f:
                    f.write(time.strftime("%H:%M:%S") + f" {tag} rc={r.returncode} {(r.stderr or '')[:160]}\n")
        except Exception as e:
            with (HERE / "input.log").open("a") as f:
                f.write(time.strftime("%H:%M:%S") + f" {tag} exc {e!r}\n")
    threading.Thread(target=run, daemon=True).start()


def _run_osascript(script: str, tag: str):
    def run():
        try:
            r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
            err = " ".join(x for x in (r.stderr or "").split() if "ApplePersistence" not in x and "osascript[" not in x and not x.startswith("2026-"))
            if r.returncode != 0:
                with (HERE / "input.log").open("a") as f:
                    f.write(time.strftime("%H:%M:%S") + f" {tag} rc={r.returncode} {err[:160]}\n")
        except Exception as e:
            with (HERE / "input.log").open("a") as f:
                f.write(time.strftime("%H:%M:%S") + f" {tag} exc {e!r}\n")
    threading.Thread(target=run, daemon=True).start()


def _translate(ev: dict) -> list[dict]:
    """鍵盤ページの MacKeys イベント → ヘルパーのコマンド"""
    t = ev.get("type")
    mods = ev.get("mods") or {}
    if t in ("down", "up"):
        vk = ev.get("vk")
        if not isinstance(vk, int) or ev.get("code") == "TouchID":
            return []
        if not mods.get("fn") and (vk in MEDIA or vk in FN_ROW):
            if t == "down":
                if vk in MEDIA:
                    if _has("media"):
                        return [{"t": "media", "k": MEDIA[vk]}]
                    _run_media(MEDIA[vk], f"media vk={vk}")
                elif _has("syskey"):
                    k, m = FN_ROW_KEYS[vk]
                    return [{"t": "syskey", "vk": k, "mods": m}]
                else:
                    _run_osascript(FN_ROW[vk], f"fnrow vk={vk}")
            return []
        m = {k: bool(mods.get(k)) for k in ("shift", "ctrl", "alt", "meta", "fn")}
        cmds = [{"t": "key", "vk": vk, "down": t == "down", "mods": m}]
        if t == "up":
            cmds += [{"t": "key", "vk": MOD_VK[k], "down": False, "mods": {}} for k, on in m.items() if on]   # 修飾キーを残さない
        return cmds
    if t == "text":
        # 日本語 IME（ひらがな入力）が有効だと Unicode 文字列の注入を IME が握って入らない。
        # JIS の「英数」キー（vk 102）を先に打って英字モードにしてから入れる（2026-11-06 テキストエディットで確認）
        s = str(ev.get("text", ""))[:200]
        return (_tap(VK["eisu"], {}) + [{"t": "text", "s": s}]) if s else []
    if t == "move":
        _hover["moved"] = time.time()   # 動かしている印（カーソル直下の部品を見る間）
        dx, dy = float(ev.get("dx", 0)), float(ev.get("dy", 0))
        # 同じ要求の中の後の絶対位置のために、見込みのカーソルも動かす。最初の絶対位置より前の相対の動きも、今のカーソルから数える（レビュー 217 の気づき）
        base = _pred["cur"] if _pred["cur"] is not None else _cursor_fast()
        if base is not None:
            w, h = _display_size()
            _pred["cur"] = (max(0.0, min(w - 1.0, base[0] + dx)), max(0.0, min(h - 1.0, base[1] + dy)))
        return [{"t": "move", "dx": dx, "dy": dy}]
    if t == "click":
        return [{"t": "click", "button": "right" if ev.get("button") == "right" else "left", "count": int(ev.get("count", 1) or 1)}]
    if t == "dragstart":
        return [{"t": "drag", "on": True}]
    if t == "dragend":
        return [{"t": "drag", "on": False}]
    if t == "scroll":
        return [{"t": "scroll", "dx": float(ev.get("dx", 0)) * 3, "dy": float(ev.get("dy", 0)) * 3}]
    if t == "swipe":
        d = SWIPE.get(ev.get("dir"))
        if not d:
            return []
        return _sys_key(VK[d[0]], d[1])
    if t == "pinch4":
        return _sys_key(VK["launchpad"], {}) if ev.get("dir") == "in" else _sys_key(VK["f11"], {})
    if t == "lookup":
        return _sys_key(VK["d"], {"ctrl": True, "meta": True})
    if t == "reset":       # 押しっぱなしをほどく: 左ボタンを離し、修飾キーを全部離す
        ups = [{"t": "key", "vk": vk, "down": False, "mods": {}} for vk in (56, 60, 59, 62, 58, 61, 55, 54, 63)]
        return [{"t": "drag", "on": False}] + ups
    if t == "tapabs":      # 画面を直接タップ: その場所へ移動してクリック
        cmds = _move_abs(float(ev.get("u", 0.5)), float(ev.get("v", 0.5)))
        return cmds + [{"t": "click", "button": "right" if ev.get("button") == "right" else "left", "count": int(ev.get("count", 1) or 1)}] if cmds else []
    if t == "moveabs":     # 画面を直接触った場所へ移動だけ（2本指スクロールの前など）
        return _move_abs(float(ev.get("u", 0.5)), float(ev.get("v", 0.5)))
    if t == "zoomstep":   # ページ側がピンチを段階に丸めて送る: dir = in|out
        return _tap(VK["semicolon"], {"meta": True, "shift": True}) if ev.get("dir") == "in" else _tap(VK["minus"], {"meta": True})
    return []


import subprocess, functools

_lowres = {"at": 0.0, "v": False}


def _lowres_active():
    """解像度の常駐（mac-lowres）が仮想の画面で拡大している間か。.lowres-state.json を 1 秒だけ覚える。
    拡大している間はルーペ（押せる部品に近づくと出る小窓）を出さない"""
    now = time.time()
    if now - _lowres["at"] < 1.0:
        return _lowres["v"]
    v = False
    try:
        v = bool(json.loads((HERE / ".lowres-state.json").read_text()).get("active"))
    except Exception:
        v = False
    _lowres.update(at=now, v=v)
    return v


_dsize = {"at": 0.0, "v": None}
_cgd = None


def _display_size():
    """メインディスプレイの大きさ（ポイント）。CGEvent の座標系。
    2 秒だけ覚える（前は 1 回読んだら覚えたままだった）。解像度の常駐（mac-lowres）が見ている間だけ
    主の画面を 1280×720 の仮想の画面に替えるので、替わった後のタップの位置がずれないように読み直す（2026-11-26）。
    毎フレーム（X-Cursor）呼ばれるので、osascript でなく CoreGraphics を ctypes で直接呼ぶ"""
    global _cgd
    now = time.time()
    if _dsize["v"] and now - _dsize["at"] < 2.0:
        return _dsize["v"]
    v = None
    try:
        if _cgd is None:
            _cgd = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

            class _CGRect(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double), ("w", ctypes.c_double), ("h", ctypes.c_double)]
            _cgd.CGMainDisplayID.restype = ctypes.c_uint32
            _cgd.CGDisplayBounds.restype = _CGRect
            _cgd.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        b = _cgd.CGDisplayBounds(_cgd.CGMainDisplayID())
        if b.w > 0 and b.h > 0:
            v = (float(b.w), float(b.h))
    except Exception:
        v = None
    if v is None:
        try:
            out = subprocess.run(["osascript", "-l", "JavaScript", "-e",
                'ObjC.import("CoreGraphics"); var b=$.CGDisplayBounds($.CGMainDisplayID()); JSON.stringify({w:b.size.width,h:b.size.height})'],
                capture_output=True, text=True, timeout=5).stdout.strip()
            d = json.loads(out)
            v = (float(d["w"]), float(d["h"]))
        except Exception:
            return _dsize["v"] or (2048.0, 1332.0)
    _dsize.update(at=now, v=v)
    return v


import ctypes, ctypes.util
_cg = None


# カーソル直下の部品の種類（AXUIElementCopyElementAtPosition）。押せる部品（ボタン・メニュー・リンク・タブ・Dock の項目など）の上にあるときだけ
# iOS 側が拡大の小窓を出す。
# カーソルを動かしている間（move から 1.5 秒）だけ 0.1 秒ごとに見る。1 回 1〜20ms。サーバーの実行環境（launchd の uv）は AXIsProcessTrusted が true（2026-11-09 に確認）
HOT_ROLES = {"AXButton", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXMenuItem", "AXMenuBarItem", "AXLink", "AXTab",
             "AXDisclosureTriangle", "AXSlider", "AXIncrementor", "AXComboBox", "AXTextField", "AXSearchField", "AXDockItem", "AXColorWell",
             "AXToolbar", "AXSegmentedControl", "AXSwitch", "AXStepper"}
HOT_SUBROLES = {"AXCloseButton", "AXMinimizeButton", "AXZoomButton", "AXFullScreenButton", "AXToolbarButton", "AXTabButton", "AXSwitch",
                "AXToggle", "AXSearchField", "AXSecureTextField", "AXTextLink", "AXDecrementArrow", "AXIncrementArrow"}
_hover = {"moved": 0.0, "hot": False, "role": None, "thread": None}
_ax = None
# 「近づいたら」の半径（Mac の画面のポイント）。合わさってから出ても狙えないので、少し手前で出す
NEAR_RADII = (30, 60)
_NEAR_DIRS = [(1, 0), (-1, 0), (0, 1), (0, -1), (0.7071, 0.7071), (-0.7071, 0.7071), (0.7071, -0.7071), (-0.7071, -0.7071)]


def _is_hot(r):
    return bool(r and (r[0] in HOT_ROLES or r[1] in HOT_SUBROLES))


def _cursor_hot():
    """カーソルの直下か近く（NEAR_RADII の 8 方向）に押せる部品があるか。(hot, 直下の role)"""
    cur = _cursor_fast()
    if not cur:
        return False, None
    if _has("hot"):
        # 補助プログラムがアクセシビリティで読む。点の順は直下 → 近い輪 → 遠い輪（当たった所で止める）
        pts = [[cur[0], cur[1]]] + [[cur[0] + dx * rad, cur[1] + dy * rad] for rad in NEAR_RADII for dx, dy in _NEAR_DIRS]
        try:
            r = _pcall({"t": "hot", "pts": pts, "roles": sorted(HOT_ROLES), "subs": sorted(HOT_SUBROLES)}) or {}
        except Exception:
            return False, None
        r0 = tuple(r["r0"]) if isinstance(r.get("r0"), list) else None
        return (isinstance(r.get("hit"), int) and r["hit"] >= 0), r0
    r0 = _role_at(cur[0], cur[1])
    if _is_hot(r0):
        return True, r0
    for rad in NEAR_RADII:
        for dx, dy in _NEAR_DIRS:
            if _is_hot(_role_at(cur[0] + dx * rad, cur[1] + dy * rad)):
                return True, r0
    return False, r0


def _cursor_role():
    """カーソル直下の部品の (role, subrole)。取れなければ None"""
    cur = _cursor_fast()
    return _role_at(cur[0], cur[1]) if cur else None


def _role_at(x, y):
    """画面上の点 (x, y) にある部品の (role, subrole)。取れなければ None"""
    global _ax
    try:
        if _ax is None:
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFStringGetCString.restype = ctypes.c_bool
            cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
            ax.AXUIElementCreateSystemWide.restype = ctypes.c_void_p
            ax.AXUIElementCopyElementAtPosition.restype = ctypes.c_int
            ax.AXUIElementCopyElementAtPosition.argtypes = [ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.POINTER(ctypes.c_void_p)]
            ax.AXUIElementCopyAttributeValue.restype = ctypes.c_int
            ax.AXUIElementCopyAttributeValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            utf8 = 0x08000100
            _ax = {"cf": cf, "ax": ax, "sys": ax.AXUIElementCreateSystemWide(), "utf8": utf8,
                   "role": cf.CFStringCreateWithCString(None, b"AXRole", utf8), "sub": cf.CFStringCreateWithCString(None, b"AXSubrole", utf8)}
        cf, ax = _ax["cf"], _ax["ax"]
        el = ctypes.c_void_p()
        if ax.AXUIElementCopyElementAtPosition(_ax["sys"], float(x), float(y), ctypes.byref(el)) != 0 or not el:
            return None

        def attr(key):
            v = ctypes.c_void_p()
            if ax.AXUIElementCopyAttributeValue(el, key, ctypes.byref(v)) != 0 or not v:
                return None
            buf = ctypes.create_string_buffer(256)
            ok = cf.CFStringGetCString(v, buf, 256, _ax["utf8"])
            cf.CFRelease(v)
            return buf.value.decode() if ok else None
        r = (attr(_ax["role"]), attr(_ax["sub"]))
        cf.CFRelease(el)
        return r
    except Exception:
        return None


def _hover_poll():
    while True:
        try:
            if time.time() - _hover["moved"] < 1.5:
                hot, r = _cursor_hot()
                _hover["role"] = r
                _hover["hot"] = hot
                time.sleep(0.1)
            else:
                _hover["hot"] = False
                time.sleep(0.2)
        except Exception:
            time.sleep(0.5)


def _hover_start():
    if _hover["thread"] is None:
        t = threading.Thread(target=_hover_poll, daemon=True)
        _hover["thread"] = t
        t.start()


def _cursor_fast():
    """CGEventGetLocation を ctypes で呼ぶ（毎フレーム呼べる速さ）。失敗したら None"""
    global _cg
    try:
        if _cg is None:
            _cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            _cg.CGEventCreate.restype = ctypes.c_void_p
            _cg.CGEventCreate.argtypes = [ctypes.c_void_p]

            class CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]
            _cg.CGEventGetLocation.restype = CGPoint
            _cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
            _cg.CFRelease.argtypes = [ctypes.c_void_p]
        ev = _cg.CGEventCreate(None)
        if not ev:
            return None
        p = _cg.CGEventGetLocation(ev)
        _cg.CFRelease(ev)
        return float(p.x), float(p.y)
    except Exception:
        return None


def _cursor():
    fast = _cursor_fast()
    if fast is not None:
        return fast
    try:
        out = subprocess.run(["osascript", "-l", "JavaScript", "-e",
            'ObjC.import("CoreGraphics"); var e=$.CGEventCreate(null); var p=$.CGEventGetLocation(e); JSON.stringify({x:p.x,y:p.y})'],
            capture_output=True, text=True, timeout=5).stdout.strip()
        d = json.loads(out)
        return float(d["x"]), float(d["y"])
    except Exception:
        return None


# 1 つの要求の中のカーソルの見込み。要求の出来事は全部訳してからまとめてヘルパーへ送るので、2 つ目からの絶対位置は
# 動かす前のカーソルでなく、前の出来事で動いた後の位置から数える（2026-11-27 レビュー 216: ポインタの追従（409）の位置と押した位置が
# 同じ要求に入ると、クリックが「追従の位置＋押した位置−もとのカーソル」の所で起きた）
_pred: dict = {"cur": None}


def _move_abs(u: float, v: float) -> list[dict]:
    """画面上の相対位置 (u,v) へカーソルを動かすコマンド列"""
    w, h = _display_size()
    tx, ty = max(0.0, min(1.0, u)) * (w - 1), max(0.0, min(1.0, v)) * (h - 1)
    cur = _pred["cur"] if _pred["cur"] is not None else _cursor()
    if cur is None:
        return []
    _pred["cur"] = (tx, ty)
    return [{"t": "move", "dx": tx - cur[0], "dy": ty - cur[1]}]


MOD_VK = {"shift": 56, "ctrl": 59, "alt": 58, "meta": 55, "fn": 63}


def _tap(vk: int, mods: dict) -> list[dict]:
    m = {k: bool(mods.get(k)) for k in ("shift", "ctrl", "alt", "meta", "fn")}
    cmds = [{"t": "key", "vk": vk, "down": True, "mods": m}, {"t": "key", "vk": vk, "down": False, "mods": m}]
    # 修飾キーのフラグを付けたキーを打つだけだと、OS 側で修飾キーが押しっぱなしのまま残ることがある
    # （2026-11-09: ⌃ が残って全部のクリックが右クリック扱いになり「右クリックでロック」、Device Hub の ⌘→ も効かなくなった）。使った修飾キーを明示的に離す
    cmds += [{"t": "key", "vk": MOD_VK[k], "down": False, "mods": {}} for k, on in m.items() if on]
    return cmds


# 最前面のアプリで「文字の入力欄」にフォーカスがあるか。iOS 側がソフトキーボードを自動で出すために使う
# System Events の AXFocusedUIElement の role を 0.5 秒ごとに見る（見ている人がいる間だけ）。
# 入力欄が無い・取れないアプリ（Device Hub など）はエラーになるので「無い」と扱う
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}
_FOCUS_SCRIPT = 'tell application "System Events" to tell (first process whose frontmost is true) to get {role, subrole, position, size} of (value of attribute "AXFocusedUIElement")'
_focus = {"text": False, "rect": None, "thread": None}


def _focus_poll():
    while True:
        try:
            if WANT.exists() and time.time() - WANT.stat().st_mtime < 5 and _has("focus"):
                # 補助プログラムがアクセシビリティで読む（osascript と System Events を使わない）
                f = _pcall({"t": "focus"}) or {}
                now = f.get("role") in TEXT_ROLES
                rect = None
                if now and all(k in f for k in ("x", "y", "w", "h")):
                    dw, dh = _display_size()
                    rect = f"{f['x'] / max(1, dw):.4f},{f['y'] / max(1, dh):.4f},{f['w'] / max(1, dw):.4f},{f['h'] / max(1, dh):.4f}"
                _focus["rect"] = rect
                raw = f"helper role={f.get('role')!r} sub={f.get('subrole')!r}"
                if raw != _focus.get("raw"):
                    _focus["raw"] = raw
                    with (HERE / "input.log").open("a") as fh:
                        fh.write(time.strftime("%H:%M:%S") + f" focus text={now} {raw}\n")
                _focus["text"] = now
            elif WANT.exists() and time.time() - WANT.stat().st_mtime < 5:
                r = subprocess.run(["osascript", "-e", _FOCUS_SCRIPT], capture_output=True, text=True, timeout=5)
                parts = [x.strip() for x in (r.stdout or "").strip().split(",")]
                now = r.returncode == 0 and len(parts) >= 2 and parts[0] in TEXT_ROLES
                rect = None
                if now and len(parts) >= 6:
                    try:
                        x, y, w, h = (float(v) for v in parts[2:6])
                        dw, dh = _display_size()
                        rect = f"{x / max(1, dw):.4f},{y / max(1, dh):.4f},{w / max(1, dw):.4f},{h / max(1, dh):.4f}"   # 入力欄の位置と大きさ（画面に対する割合。iOS 側が拡大する）
                    except Exception:
                        rect = None
                _focus["rect"] = rect
                err = " ".join(x for x in (r.stderr or "").split() if "ApplePersistence" not in x and "osascript[" not in x and not x.startswith("2026-"))
                raw = f"rc={r.returncode} out={parts} err={err[-120:]!r}"
                if raw != _focus.get("raw"):   # 結果が変わったときだけ操作の記録に残す（効かないときの原因調べ）
                    _focus["raw"] = raw
                    with (HERE / "input.log").open("a") as f:
                        f.write(time.strftime("%H:%M:%S") + f" focus text={now} {raw}\n")
                _focus["text"] = now
            else:
                _focus["text"] = False
                time.sleep(1.0)
                continue
        except Exception:
            _focus["text"] = False
        time.sleep(0.5)


def _focus_start():
    if _focus["thread"] is None:
        t = threading.Thread(target=_focus_poll, daemon=True)
        _focus["thread"] = t
        t.start()


def _sys_key(vk: int, mods: dict) -> list[dict]:
    """OS のショートカット（Mission Control・デスクトップの切り替え・Launchpad・調べる）は、ヘルパーの CGEvent では効かず
    System Events の key code なら効く（2026-11-09 に確認）。ここで osascript を裏で走らせ、ヘルパーには何も送らない"""
    release = [{"t": "key", "vk": v, "down": False, "mods": {}} for v in (56, 60, 59, 62, 58, 61, 55, 54, 63)]
    if _has("syskey"):
        # 補助プログラムが修飾キーの離しの後に System Events で押す（サーバ本体に許可を持たせない）
        return release + [{"t": "syskey", "vk": int(vk), "mods": {k: bool(mods.get(k)) for k in ("ctrl", "alt", "shift", "meta")}}]
    using = [n for k, n in (("ctrl", "control down"), ("alt", "option down"), ("shift", "shift down"), ("meta", "command down")) if mods.get(k)]
    script = f"tell application \"System Events\" to key code {int(vk)}" + (f" using {{{', '.join(using)}}}" if using else "")

    def run():
        try:
            r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
            err = (r.stderr or "").replace("\n", " ")
            # 結果を操作の記録に残す（効かないときの原因調べ。ApplePersistence の行は捨てる）
            err = " ".join(x for x in err.split(" ") if x and "ApplePersistence" not in x and "osascript[" not in x and not x.startswith("2026-"))
            with (HERE / "input.log").open("a") as f:
                f.write(time.strftime("%H:%M:%S") + f" sys_key rc={r.returncode} {script!r} {err[:200]}\n")
        except Exception as e:
            try:
                with (HERE / "input.log").open("a") as f:
                    f.write(time.strftime("%H:%M:%S") + f" sys_key exception {e}\n")
            except Exception:
                pass
    def run_later():
        time.sleep(0.06)   # 先に返す修飾キーの離し（ヘルパー）が届いてから押す
        run()
    threading.Thread(target=run_later, daemon=True).start()
    # 修飾キーを全部離してから押す（2026-11-27: アプリから ⌘ の押し・離しが続いて Mac の ⌘ が押されたままになり、
    # 払いの ⌃→ が ⌃⌘→ になってデスクトップが移らなかった）
    return [{"t": "key", "vk": v, "down": False, "mods": {}} for v in (56, 60, 59, 62, 58, 61, 55, 54, 63)]


# 画面ヘルパーの解像度は launchd の起動引数（mac-screen <dir> <幅> <fps> <品質>）で決まる。
# バイナリは変えないので TCC（画面収録）の許可はそのまま。幅 1280 では拡大しても文字が読めない（本人 2026-11-09）ので、
# iOS アプリから幅を切り替えられるようにする。ディスプレイのポイント幅（2048）が上限（ヘルパーは scale ≤ 1）。
import plistlib
SCREEN_LABEL = "com.remotecode.mac-screen"   # register で config の jobs_prefix から決め直す
SCREEN_PLIST = Path.home() / "Library/LaunchAgents" / f"{SCREEN_LABEL}.plist"
SCREEN_WIDTHS = (960, 1280, 2048)


def _screen_config():
    try:
        pl = plistlib.loads(SCREEN_PLIST.read_bytes())
        a = pl.get("ProgramArguments", [])
        w, h = _display_size()
        return {"ok": True, "width": int(a[2]) if len(a) > 2 else 1280, "fps": float(a[3]) if len(a) > 3 else 12.0,
                "quality": float(a[4]) if len(a) > 4 else 0.55, "display": [w, h], "choices": list(SCREEN_WIDTHS)}
    except Exception as e:
        return {"ok": False, "error": str(e), "choices": list(SCREEN_WIDTHS)}


def _set_screen_config(width: int, fps: "float | None" = None, quality: "float | None" = None):
    pl = plistlib.loads(SCREEN_PLIST.read_bytes())
    a = list(pl.get("ProgramArguments", []))
    while len(a) < 5:
        a.append(["", "", "1280", "12", "0.55"][len(a)])
    a[2] = str(int(width)); a[3] = str(fps if fps is not None else float(a[3])); a[4] = str(quality if quality is not None else float(a[4]))
    pl["ProgramArguments"] = a
    SCREEN_PLIST.write_bytes(plistlib.dumps(pl))
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{SCREEN_LABEL}"], capture_output=True)
    # bootout の直後は bootstrap が I/O error で失敗することがある（2026-11-09）。少し待って繰り返す
    last = ""
    for _ in range(8):
        time.sleep(0.7)
        r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(SCREEN_PLIST)], capture_output=True, text=True)
        if r.returncode == 0:
            return {"ok": True, **_screen_config()}
        last = (r.stderr or r.stdout).strip()
    return {"ok": False, "error": f"ヘルパーを起動し直せません: {last}"}


def _ready() -> dict:
    """使える機能の一覧（/api/features の mactab）のための確かめ。画面を取らせない（.want に触らない）"""
    if not SOCK.exists():
        return {"on": False, "why": "Mac タブの補助プログラムが動いていません"}
    try:
        r = _call([{"t": "status"}]) or {}
    except Exception:
        return {"on": False, "why": "Mac タブの補助プログラムに接続できません"}
    if not r.get("trusted"):
        return {"on": False, "why": "「Remote Code 操作」の許可がありません（システム設定 → プライバシーとセキュリティ →「アクセシビリティ」、macOS 27 は「デバイスの制御とデータへのアクセス」で入れる）"}
    return {"on": True}


def register(app, config):
    global SCREEN_LABEL, SCREEN_PLIST
    from pydantic import BaseModel
    _set_dir(config)
    SCREEN_LABEL = (config or {}).get("jobs_prefix", "com.remotecode.") + "mac-screen"
    SCREEN_PLIST = Path.home() / "Library/LaunchAgents" / f"{SCREEN_LABEL}.plist"

    class ScreenConfigReq(BaseModel):
        width: int
        fps: float | None = None
        quality: float | None = None

    @app.get("/api/ext/mactab/screen-config")
    @app.get("/api/ext/mackeys/screen-config")   # 古い口（0.2.34 までのビルド用。0.2.35 が入ったら消す）
    def mactab_screen_config():
        return _screen_config()

    @app.post("/api/ext/mactab/screen-config")
    @app.post("/api/ext/mackeys/screen-config")   # 古い口（0.2.34 までのビルド用。0.2.35 が入ったら消す）
    def mactab_set_screen_config(req: ScreenConfigReq):
        if req.width not in SCREEN_WIDTHS:
            return {"ok": False, "error": f"幅は {SCREEN_WIDTHS} のどれか"}
        try:
            return _set_screen_config(req.width, req.fps, req.quality)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    class InputReq(BaseModel):
        events: list[dict]

    @app.get("/api/ext/mactab/ready")
    def mactab_ready():
        return _ready()

    @app.get("/api/ext/mactab/status")
    @app.get("/api/ext/mackeys/status")   # 古い口（0.2.34 までのビルド用。0.2.35 が入ったら消す）
    def mactab_status():
        return _status()

    @app.post("/api/ext/mactab/prompt")
    @app.post("/api/ext/mackeys/prompt")   # 古い口（0.2.34 までのビルド用。0.2.35 が入ったら消す）
    def mactab_prompt():
        try:
            return _call([{"t": "prompt"}]) or {"ok": False}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    from fastapi import Response
    from fastapi.responses import StreamingResponse

    @app.get("/api/ext/mactab/frame.jpg")
    @app.get("/api/ext/mackeys/frame.jpg")   # 古い口（0.2.34 までのビルド用。0.2.35 が入ったら消す）
    def mactab_frame(after: float = 0.0, wait: float = 0.0):
        """最新の 1 枚。after（前に受け取った枚の時刻）より新しい枚が出るまで最長 wait 秒待つ（長いポーリング）。
        iOS アプリはこれを 1 枚ずつ取りに来る。MJPEG の押し出しだと回線が細いとき未送信の枚が溜まって遅れが積み上がる
        取りに来る形なら遅れは回線 1 往復＋転送時間で頭打ちになる。
        新しい枚が無ければ 204。応答ヘッダー X-Frame-Time に枚の時刻（epoch 秒）"""
        t_in = time.time()   # 計測（iOS 条件 388）: サーバの中でかかった時間（新しい枚を待った時間を含む）を X-Server-Ms で返す
        deadline = time.time() + max(0.0, min(wait, 25.0))
        woke = 0.0
        _focus_start()
        _hover_start()
        while True:
            try:
                WANT.touch()
                if time.time() - woke > 20:
                    woke = time.time()
                    subprocess.Popen(["caffeinate", "-u", "-d", "-t", "30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                st = FRAME.stat() if FRAME.exists() else None
                if st and st.st_mtime > after + 1e-6:
                    data = FRAME.read_bytes()
                    if data:
                        now = time.time()
                        headers = {"Cache-Control": "no-store", "X-Frame-Time": repr(st.st_mtime), "X-Text-Focus": "1" if _focus["text"] else "0",
                                   # 計測（iOS 条件 388）: 送った時刻と、要求を受けてから返すまでの時間（ミリ秒）。アプリが通信・遅れを分けて出す
                                   "X-Server-Now": repr(now), "X-Server-Ms": f"{(now - t_in) * 1000:.1f}"}
                        if _focus["text"] and _focus.get("rect"):
                            headers["X-Focus-Rect"] = _focus["rect"]
                        headers["X-Cursor-Hot"] = "1" if _hover["hot"] and not _lowres_active() else "0"   # カーソルが押せる部品の上（小窓の合図。条件 199）。解像度を下げて拡大している間は出さない
                        cur = _cursor_fast()   # カーソルの周りの拡大表示（iOS 側）のため、位置を画面に対する割合で添える
                        if cur:
                            w, h = _display_size()
                            headers["X-Cursor"] = f"{cur[0] / max(1, w):.4f},{cur[1] / max(1, h):.4f}"
                        return Response(content=data, media_type="image/jpeg", headers=headers)
            except Exception:
                pass
            if time.time() >= deadline:
                h204 = {"Cache-Control": "no-store", "X-Text-Focus": "1" if _focus["text"] else "0"}
                if _focus["text"] and _focus.get("rect"):
                    h204["X-Focus-Rect"] = _focus["rect"]
                h204["X-Cursor-Hot"] = "1" if _hover["hot"] and not _lowres_active() else "0"
                return Response(status_code=204, headers=h204)
            time.sleep(0.005)   # 新しい枚に気づくまでの待ちを最大 5ms に（前は 0.02 秒。iOS 条件 388。stat を 1 秒に 200 回、見ている間だけ）

    @app.get("/api/ext/mactab/stream.mjpg")
    @app.get("/api/ext/mackeys/stream.mjpg")   # 古い口（0.2.34 までのビルド用。0.2.35 が入ったら消す）
    def mactab_stream():
        """MJPEG（multipart/x-mixed-replace）。<img src> で流れる。見ている間だけ .want を touch して画面ヘルパーを動かす"""
        def gen():
            last = 0.0
            idle = 0
            woke = 0.0
            while True:
                try:
                    WANT.touch()
                    # 誰かが見ている間は Mac の表示を起こしておく（フタを閉じた Mac は表示が消えると ScreenCaptureKit が
                    # ディスプレイを返さず「no display」になる。2026-11-08 に caffeinate -u -d で復帰することを確認）
                    if time.time() - woke > 20:
                        woke = time.time()
                        try:
                            subprocess.Popen(["caffeinate", "-u", "-d", "-t", "30"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        except Exception:
                            pass
                    st = FRAME.stat() if FRAME.exists() else None
                    if st and st.st_mtime != last:
                        last = st.st_mtime
                        data = FRAME.read_bytes()
                        if data:
                            yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n"
                            idle = 0
                            time.sleep(0.03)
                            continue
                    idle += 1
                    time.sleep(0.05)
                except GeneratorExit:
                    return
                except Exception:
                    time.sleep(0.2)
        return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame", headers={"Cache-Control": "no-store"})

    INPUT_LOG = HERE / "input.log"

    def _log_input(events: list[dict]):
        """届いた操作を 1 行ずつ残す（原因調べ用。2026-11-09 トラックパッドのドラッグでカーソルが飛ぶ）。5000 行を超えたら半分に切る"""
        try:
            ts = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
            parts = []
            hovers = sum(1 for ev in events if ev.get("hover"))
            events = [ev for ev in events if not ev.get("hover")]   # ポインタの追従（409）は行を埋めるので数だけ残す
            if hovers and not events:
                return   # 追従だけの要求は書かない
            if hovers:
                parts.append(f"hover×{hovers}")
            for ev in events:
                t = ev.get("type")
                if t in ("move", "scroll"):
                    parts.append(f"{t}({ev.get('dx', 0):.1f},{ev.get('dy', 0):.1f}{',drag' if ev.get('drag') else ''})")
                elif t in ("tapabs", "moveabs"):
                    parts.append(f"{t}({ev.get('u', 0):.3f},{ev.get('v', 0):.3f},{ev.get('button', '')},{ev.get('count', '')})")
                elif t == "click":
                    parts.append(f"click({ev.get('button', 'left')},{ev.get('count', 1)})")
                elif t in ("swipe", "pinch4", "zoomstep"):
                    parts.append(f"{t}({ev.get('dir', '')})")
                elif t in ("down", "up"):   # キーの番号と修飾も残す（2026-11-27 トラックパッドの払いの直後にキーの押し・離しが続き、何のキーかを見るため）
                    m = "".join(k[0] for k, on in (ev.get("mods") or {}).items() if on)
                    parts.append(f"{t}({ev.get('vk')}{',' + m if m else ''})")
                else:
                    parts.append(str(t))
            with INPUT_LOG.open("a") as f:
                f.write(ts + " " + " ".join(parts) + "\n")
            if INPUT_LOG.stat().st_size > 400_000:
                lines = INPUT_LOG.read_text().splitlines()[-2500:]
                INPUT_LOG.write_text("\n".join(lines) + "\n")
        except Exception:
            pass

    @app.post("/api/ext/mactab/input")
    @app.post("/api/ext/mackeys/input")   # 古い口（0.2.34 までのビルド用。0.2.35 が入ったら消す）
    def mactab_input(req: InputReq):
        _log_input(req.events[:500])
        cmds = []
        _pred["cur"] = None   # 要求ごとに見込みを捨てる（最初の絶対位置は今のカーソルから数える）
        for ev in req.events[:500]:
            cmds.extend(_translate(ev))
        _pred["cur"] = None
        if not cmds:
            return {"ok": True, "sent": 0}
        try:
            _call(cmds)
            return {"ok": True, "sent": len(cmds)}
        except Exception as e:
            return {"ok": False, "sent": 0, "error": str(e)}
