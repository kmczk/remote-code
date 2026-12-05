# /// script
# requires-python = ">=3.11"
# dependencies = ["fastapi", "uvicorn", "markdown", "pywebpush"]
# ///
"""Remote Code — スマホからMacのClaude Code / ターミナル / フォルダを操作するPWAのサーバー。

127.0.0.1:PORT にのみbindし、外部公開は tailscale serve 経由（Tailnet内限定・HTTPS）。
秘密情報ファイル（ドットファイル）は配信対象から除外する。
マシン固有の設定は同ディレクトリの config.json（config.example.json を参照）。
"""
import datetime
import getpass
import html as htmllib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

import markdown
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import theme as theme_mod
import usage_limit
import ai_usage
try:
    import codex_sessions   # Codex の会話を読む。配る物には入れていない（無ければ Codex の会話を扱わない）
except ImportError:
    codex_sessions = None
import apns as apns_mod
import unread as unread_mod
import suggest as suggest_mod
import rc_auth
import rc_log
import cards as cards_mod
import pages as pages_mod

HOME = Path.home()
BASE = Path(__file__).parent
STATIC = BASE / "static"
# ブラウザ用の画面（PWA）。配る物には入れていない。無ければ画面とその部品の口を出さない
HAS_PWA = (STATIC / "index.html").is_file()

DEFAULTS = {
    "app_name": "Remote Code",
    "port": 8787,
    "jobs_prefix": "com.remotecode.",
    "runnable_jobs": [],
    "job_names": {},  # ラベル→表示名（例: "com.example.network-watch": "ネットワーク監視"）
    "dirs": {"remotecode": str(BASE)},  # 初期値は自分自身のみ（ホーム全体を晒さない）
    "vpn_services": [],
    "push_contact": "mailto:remotecode@example.com",
    # Remote Code iOS への通知（APNs。apns.py）。鍵（.p8）は Apple Developer の Keys で作り、リポジトリの外に置く。
    # 鍵のパス・鍵の ID・チームの ID が空なら APNs は送らない（Web Push だけ）
    "apns_key_path": "",
    "apns_key_id": "",
    "apns_team_id": "",
    "apns_topic": "jp.kmczk.remotecode",
    # 通知の中継（工程表 4-4）の URL。配った Mac は Apple の鍵を持たず、アプリが中継で受け取った送る鍵（relay_key）で送る。
    # 空なら中継を使わない（鍵を持つ Mac は直に送る）
    "push_relay": "",
    "theme": "purple",
    "logo": {},          # ロゴ表示スロットの中身 {"image","text","color"}。空ならロゴを出さない
    "claude_bin": "",
    "codex_bin": "",
    "tmux_bin": "",
    # Claudeの利用枠（/usage相当）のキャッシュ。statuslineが更新しているものを読むだけ
    "usage_cache": "~/.claude/.usage-cache.json",
    # macOSの許可ダイアログ監視: Claude由来のダイアログを自動で「許可」する（後述のdialogwatch）。
    # 既定は手動（本文を読んで会話画面から押す）
    "dialog_auto_allow": False,
    # 画面ロックの解除（dialogwatch経由。キーチェーンの remotecode-unlock にログインパスワードが要る）。
    # dialog_auto_unlock: ロック中に許可ダイアログが出たら自動で解除して押す。
    # dialog_relock: 自動解除で押したあと画面を消してロックし直す
    "dialog_auto_unlock": False,
    "dialog_relock": True,
    "dialog_unlock_service": "remotecode-unlock",
    # 一覧・通知から隠すtmuxセッション名の正規表現（例: ["^agent(-|$)"]）。
    # 別の仕組み（cockpit等）が面倒を見ている作業用セッションを、ここの一覧に混ぜない
    "hidden_sessions": [],
    # 提案（suggest.py）。新しく届いた連絡（LINE・Gmail など）から提案を見つけ、会話を作って本人に聞く。既定は止めておく。
    # 書き方は README の「提案」と config.example.json
    "suggest": {},
    # アプリがつなぐ URL（QR に入れる）。空なら Tailscale の名前から作る（rc_auth.public_url）
    "public_url": "",
    # 使える機能（/api/features）の上書き。{"dialogs": true} のように書く。
    # dialogs・unlock・restart・progress は既定で切る（配るサーバでは年明け・本人専用。工程表 2 章）
    "features": {},
    # 資料のページの置き場 {"dir": "<Mac の上のフォルダ>", "url": "/share/"}。アプリは dir の下のファイルを url の下で開く
    "pages": {},
    # アプリのホームの「変更点」のページの URL（絶対か /share/… の相対）。空なら出さない
    "notes_url": "",
}


def _load_config_file() -> dict:
    """config.json を読む。無ければ空。壊れていても起動は止めない（止めると launchd の
    KeepAlive が再起動ループになる）。null の値は DEFAULTS を上書きしない（import 時に
    int(None) 等で落ちる）"""
    try:
        raw = json.loads((BASE / "config.json").read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"[config] config.json を読めないため既定値で起動します: {e}", file=sys.stderr, flush=True)
        return {}
    if not isinstance(raw, dict):
        print("[config] config.json がオブジェクトでないため既定値で起動します", file=sys.stderr, flush=True)
        return {}
    return {k: v for k, v in raw.items() if v is not None}


CONFIG = {**DEFAULTS, **_load_config_file()}

PALETTE = theme_mod.palette(CONFIG["theme"])
THEMED_ICONS = BASE / ".themed-icons"  # setup.shがテーマ色で生成するPNG置き場
BOOT_ID = uuid.uuid4().hex  # 再起動のたびに変わる。フロントの「更新されました」検知用

PORT = int(CONFIG["port"])
JOBS_PREFIX = CONFIG["jobs_prefix"]
RUNNABLE_JOBS = CONFIG["runnable_jobs"]
JOB_NAMES = CONFIG["job_names"]
# setup.shが入れる標準ジョブの既定表示名（config.jsonのjob_namesで上書き可）
DEFAULT_JOB_NAMES = {
    "server": f"{CONFIG['app_name']}サーバー",
    "ttyd": "Webターミナル",
    "network-watch": "テザリング自動切替/接続",
    "tether-release": "テザリング自動切替/解除",
    "dialogwatch": "許可ダイアログ監視",
}
VPN_SERVICES = CONFIG["vpn_services"]

# ターミナル新規セッション・資料タブ共通のディレクトリallowlist（これ以外は一切触らせない）
DIRS = {k: Path(os.path.expanduser(v)) for k, v in CONFIG["dirs"].items()}

TMUX = CONFIG["tmux_bin"] or shutil.which("tmux") \
    or ("/opt/homebrew/bin/tmux" if Path("/opt/homebrew/bin/tmux").exists() else "/usr/local/bin/tmux")
CLAUDE_BIN = CONFIG["claude_bin"] or shutil.which("claude") or str(HOME / ".local" / "bin" / "claude")


def _tgt(name: str) -> str:
    """tmux の -t に渡すセッション指定。`=` で前方一致を禁じ（"home" が無いとき "home-2" に
    当たるのを防ぐ）、末尾の `:` でウィンドウ指定の形にする。`=name` だけだと has-session には
    通るが send-keys / capture-pane 等のペイン指定コマンドが tmux 3.6 で "can't find pane" に
    なり、貼り付けとセッション起動が全滅した（2026-10-25）。形式を変えるときは
    scripts/selfcheck.sh の往復テストを通すこと"""
    return f"={name}:"
_hidden = CONFIG["hidden_sessions"]
HIDDEN_SESSION_RES = [re.compile(pat) for pat in ([_hidden] if isinstance(_hidden, str) else _hidden)]


def _session_hidden(name: str) -> bool:
    """config.json の hidden_sessions に当たるtmuxセッションは一覧・通知に出さない"""
    return any(r.search(name) for r in HIDDEN_SESSION_RES)

CODEX_BIN = CONFIG["codex_bin"] or shutil.which("codex") or str(HOME / ".npm-global/bin/codex")


def _codex_available() -> bool:
    """Codex の会話を扱えるか（codex_sessions.py があり、codex が入っている）"""
    return codex_sessions is not None and Path(CODEX_BIN).exists()

app = FastAPI(title="Remote Code")


_JSON_LOCK = threading.RLock()  # 小さな JSON ファイルの read-modify-write を直列化する


def _write_json(path: Path, obj, indent: int | None = 1, newline: bool = False) -> None:
    """同じディレクトリに書いてから rename で差し替える。in-place の write_text だと書き途中を
    読んだ側が {} として扱い、次の保存で中身が全部消える（titles / previews / 購読で起き得た）"""
    text = json.dumps(obj, ensure_ascii=False, indent=indent) + ("\n" if newline else "")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _JSON_LOCK:
        tmp.write_text(text)
        os.replace(tmp, path)


def _serialized(fn):
    """読んで書き戻すエンドポイントを _JSON_LOCK で直列化する（同時更新で片方の変更が消えない）"""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with _JSON_LOCK:
            return fn(*a, **kw)
    return wrapper


def _cfg_for_update() -> dict:
    """設定 API が書き戻すための config.json の生の中身。壊れているときは上書きせず 500"""
    try:
        cfg = json.loads((BASE / "config.json").read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise HTTPException(500, "config.json を読めません（壊れている可能性）。手で直してください")
    if not isinstance(cfg, dict):
        raise HTTPException(500, "config.json がオブジェクトではありません")
    return cfg


def run(cmd: list[str], timeout: int = 15, quiet: bool = False) -> str:
    """外部コマンドの標準出力を返す。失敗は空文字だが、黙らせずに server.log へ1行残す
    （tmux の -t 形式ミスで全コマンドが失敗していたのに log に何も出ず気付けなかった）"""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0 and r.stderr.strip() and not quiet:
            print(f"[run] rc={r.returncode} {' '.join(map(str, cmd[:4]))}: {r.stderr.strip()[:200]}",
                  file=sys.stderr, flush=True)
        return r.stdout.strip()
    except Exception as e:
        print(f"[run] failed {' '.join(map(str, cmd[:4]))}: {e}", file=sys.stderr, flush=True)
        return ""


# ---------- 設定（フロントに公開してよい部分のみ） ----------

EXT_DIR = BASE / "extensions"


@app.get("/api/config")
def config():
    # ext_scripts: extensions/static/*.js をフロントが起動時に読み込む（マシン固有機能の追加口）
    ext_scripts = sorted(f.name for f in (EXT_DIR / "static").glob("*.js")) \
        if (EXT_DIR / "static").is_dir() else []
    # 淡色まで返すのは、画面側がCSSの配信を待たずに色を当てられるようにするため。
    # 端末に古いCSSが残っていても、こちらが後から上書きして追いつける
    return {"app_name": CONFIG["app_name"], "dirs": list(DIRS.keys()),
            "has_vpn": bool(VPN_SERVICES), "ext_scripts": ext_scripts,
            "accent": PALETTE["accent"], "accent_soft": PALETTE["soft_light"],
            "accent_soft_dark": PALETTE["soft_dark"], "logo": CONFIG["logo"],
            "boot_id": BOOT_ID}


# ---------- 設定（アクセス可能ディレクトリの編集） ----------
# 画面から dirs（新規会話の作業ディレクトリ兼フォルダタブのallowlist）を編集できる。
# サーバーはTailnet内に無認証で公開される前提のため、これはターミナル操作と同等の
# 権限しか増やさない（Tailnetは自分の端末のみで使う運用が前提）

class DirsReq(BaseModel):
    dirs: dict[str, str]


@app.get("/api/settings/dirs")
def settings_dirs_get():
    return {"dirs": {k: str(v).replace(str(HOME), "~") for k, v in DIRS.items()}}


@app.post("/api/settings/dirs")
@_serialized
def settings_dirs_set(req: DirsReq):
    if not req.dirs:
        raise HTTPException(400, "最低1つのディレクトリが必要です")
    newdirs = {}
    for name, p in req.dirs.items():
        name = name.strip()
        if not name:
            raise HTTPException(400, "表示名が空です")
        path = Path(os.path.expanduser(p.strip())).resolve()
        home = HOME.resolve()
        if path != home and home not in path.parents:
            raise HTTPException(400, f"ホームディレクトリ配下のみ指定できます: {p}")
        if not path.is_dir():
            raise HTTPException(400, f"存在しないディレクトリ: {p}")
        newdirs[name] = str(path).replace(str(home), "~")
    cfg_path = BASE / "config.json"
    cfg = _cfg_for_update()
    cfg["dirs"] = newdirs
    _write_json(cfg_path, cfg, indent=2, newline=True)
    DIRS.clear()
    DIRS.update({k: Path(os.path.expanduser(v)) for k, v in newdirs.items()})
    return {"ok": True, "dirs": newdirs}


class ThemeReq(BaseModel):
    theme: str


def _regen_themed_icons():
    """テーマ色のPWAアイコンを再生成する（ベストエフォート。失敗してもUIの色は変わる）"""
    if not HAS_PWA:
        return
    try:
        if PALETTE["is_default"]:
            shutil.rmtree(THEMED_ICONS, ignore_errors=True)
            return
        THEMED_ICONS.mkdir(exist_ok=True)
        svg = ((STATIC / "icon.svg").read_text()
               .replace("#7515FF", PALETTE["accent"])
               .replace("#9a4dff", PALETTE["accent_bright"]))
        (THEMED_ICONS / "icon.svg").write_text(svg)
        for size in (180, 512):
            subprocess.run(["qlmanage", "-t", "-s", str(size), "-o", str(THEMED_ICONS),
                            str(THEMED_ICONS / "icon.svg")], capture_output=True, timeout=30)
            gen = THEMED_ICONS / "icon.svg.png"
            if gen.exists():
                gen.rename(THEMED_ICONS / f"icon-{size}.png")
    except Exception:
        pass


@app.get("/api/settings/browse")
def settings_browse(path: str = "~"):
    """ディレクトリ追加ピッカー用のサブフォルダ一覧（ホーム配下のみ・隠しフォルダ除外）"""
    p = Path(os.path.expanduser(path)).resolve()
    home = HOME.resolve()
    if p != home and home not in p.parents:
        raise HTTPException(400, "ホームディレクトリ配下のみ選択できます")
    if not p.is_dir():
        raise HTTPException(404, "ディレクトリがありません")
    try:
        dirs = sorted((f.name for f in p.iterdir()
                       if f.is_dir() and not f.name.startswith(".")), key=str.lower)
    except PermissionError:
        dirs = []
    # recent: このフォルダの中で、Claude の履歴にあるフォルダの名前（iOS のフォルダを選ぶシートの「最近」の札。条件 353）
    hist = {cwd for cwd, _mt, _pdir in _history_folders()}
    recent = [d for d in dirs if (p / d) in hist]
    # name: そのフォルダの名前（iOS の「<名前> を選ぶ」。ホームは ~ でなくフォルダの名前にそろえる。レビュー 145 の気づき 6）
    return {"path": str(p).replace(str(home), "~"), "name": p.name, "dirs": dirs, "recent": recent}


# ---------- 開始フォルダ（iOS の新しいエージェントのシート。iOS 合格条件 352〜355） ----------
# 登録した一覧（dirs）から選ぶのでなく、Claude の履歴（~/.claude/projects）にある最近使ったフォルダと、
# 決めておいた「いつもの」から選ぶ。
# dirs は PWA のために残す

RECENT_FOLDERS_MAX = 8


def _tilde(p: Path) -> str:
    home = str(HOME.resolve())
    s = str(p)
    return "~" + s[len(home):] if s == home or s.startswith(home + "/") else s


def _usable_dir(p: Path) -> Path | None:
    """開始フォルダに使えるなら resolve した Path。ホームの下（ホーム自身を含む）・隠しフォルダを含まない・今もある。
    ~ か / で始まらない場所は断る（サーバの作業フォルダからの場所に読まれるため。レビュー 145 の気づき 9）"""
    home = HOME.resolve()
    if not (str(p).startswith("~") or str(p).startswith("/")):
        return None
    try:
        p = Path(os.path.expanduser(str(p))).resolve()
    except (OSError, RuntimeError):
        return None
    if p != home and home not in p.parents:
        return None
    if any(part.startswith(".") for part in p.relative_to(home).parts):
        return None
    return p if p.is_dir() else None


def _usual_dir() -> Path | None:
    """「いつもの」開始フォルダ。config.json の start_dir、無ければ dirs の先頭"""
    cands = ([CONFIG["start_dir"]] if CONFIG.get("start_dir") else []) + [str(v) for v in list(DIRS.values())[:1]]
    for c in cands:
        p = _usable_dir(Path(c))
        if p:
            return p
    return None


def _folder_json(p: Path, mtime: float | None = None) -> dict:
    d = {"path": _tilde(p), "name": p.name or "~"}
    if mtime:
        d["updated"] = datetime.datetime.fromtimestamp(mtime).isoformat(timespec="seconds")
    return d


@app.get("/api/folders/recent")
def folders_recent():
    """いつもの開始フォルダと、Claude の履歴にある最近使ったフォルダ（いつものを除いて新しい順に 8 件）"""
    usual = _usual_dir()
    folders = []
    for cwd, mt, _pdir in _history_folders():
        if cwd == usual:
            continue
        folders.append(_folder_json(cwd, mt))
        if len(folders) >= RECENT_FOLDERS_MAX:
            break
    return {"usual": _folder_json(usual) if usual else None, "folders": folders}


class UsualReq(BaseModel):
    path: str


@app.post("/api/folders/usual")
@_serialized
def folders_usual_set(req: UsualReq):
    """いつもの開始フォルダを替える（iOS のシートで行を長押しして「いつもの開始フォルダにする」。条件 354）"""
    p = _usable_dir(Path(req.path.strip()))
    if p is None:
        raise HTTPException(400, f"ホームの下にある、隠しでないフォルダだけ指定できます: {req.path}")
    cfg = _cfg_for_update()
    cfg["start_dir"] = _tilde(p)
    _write_json(BASE / "config.json", cfg, indent=2, newline=True)
    CONFIG["start_dir"] = _tilde(p)
    return {"ok": True, "usual": _folder_json(p)}


@app.get("/api/settings/theme")
def settings_theme_get():
    return {"theme": CONFIG.get("theme", "purple"), "accent": PALETTE["accent"],
            "presets": theme_mod.PRESETS}


@app.post("/api/settings/theme")
@_serialized
def settings_theme_set(req: ThemeReq):
    t = req.theme.strip()
    if t.lower() not in theme_mod.PRESETS and not theme_mod._HEX.match(t):
        raise HTTPException(400, "プリセット名または #RRGGBB で指定してください")
    cfg_path = BASE / "config.json"
    cfg = _cfg_for_update()
    cfg["theme"] = t
    _write_json(cfg_path, cfg, indent=2, newline=True)
    CONFIG["theme"] = t
    PALETTE.clear()
    PALETTE.update(theme_mod.palette(t))
    _regen_themed_icons()
    # 注意: ttydターミナルの配色はsetup.sh再実行でのみ反映（launchd定義のため）
    return {"ok": True, "accent": PALETTE["accent"],
            "accent_soft": PALETTE["soft_light"], "accent_soft_dark": PALETTE["soft_dark"]}


# ---------- アプリの表示名（画面のタイトルとホーム画面に追加したときの名前） ----------

class AppNameReq(BaseModel):
    name: str


@app.get("/api/settings/app-name")
def settings_app_name_get():
    return {"name": CONFIG["app_name"]}


@app.post("/api/settings/app-name")
@_serialized
def settings_app_name_set(req: AppNameReq):
    name = " ".join(req.name.split())
    if not 1 <= len(name) <= 32:
        raise HTTPException(400, "1〜32文字で指定してください")
    cfg_path = BASE / "config.json"
    cfg = _cfg_for_update()
    cfg["app_name"] = name
    _write_json(cfg_path, cfg, indent=2, newline=True)
    CONFIG["app_name"] = name
    # 既にホーム画面へ追加したアイコンの名前は、追加し直すまで変わらない
    return {"ok": True, "name": name}


# ---------- テーマ（config.jsonの"theme"でアクセントカラーを差し替える） ----------
# 静的ファイルより先にルートで定義しておくと、こちらが優先して配信される

@app.get("/")
@app.get("/index.html")
def index_html():
    # ステータスバーの色（theme-color）はHTMLに書いてあるぶんが最初に効く。
    # 固定のままだと、テーマを変えた導入先で起動の一瞬だけ元の色が出る
    if not HAS_PWA:
        return Response("Remote Code のサーバです。iPhone の Remote Code アプリからつないでください。\n",
                        media_type="text/plain; charset=utf-8")
    html = (STATIC / "index.html").read_text()
    html = re.sub(r'(<meta name="theme-color" content=")[^"]*(")',
                  rf'\g<1>{PALETTE["accent"]}\g<2>', html, count=1)
    # テーマのCSSはURLが同じままだと、端末やService Workerが前の色を掴んだままに
    # なりうる（テーマを変えたのに画面が前の色、という形で出る）。色を名前に入れて、
    # 変えたら別のURLになるようにする
    html = html.replace('href="/theme.css"',
                        f'href="/theme.css?c={PALETTE["accent"].lstrip("#")}"')
    return Response(html, media_type="text/html; charset=utf-8")


@app.get("/theme.css")
def theme_css():
    p = PALETTE
    css = (f":root{{--accent:{p['accent']};--accent-soft:{p['soft_light']};}}\n"
           f"@media (prefers-color-scheme: dark){{:root{{--accent-soft:{p['soft_dark']};}}}}\n")
    return Response(css, media_type="text/css")


@app.get("/manifest.json")
def manifest_json():
    if not HAS_PWA:
        raise HTTPException(404)
    m = json.loads((STATIC / "manifest.json").read_text())
    m["theme_color"] = PALETTE["accent"]
    m["name"] = m["short_name"] = CONFIG["app_name"]
    m.setdefault("id", "/")
    return m


@app.get("/icon.svg")
def icon_svg():
    if not HAS_PWA:
        raise HTTPException(404)
    svg = (STATIC / "icon.svg").read_text()
    svg = (svg.replace("#7515FF", PALETTE["accent"])
              .replace("#9a4dff", PALETTE["accent_bright"]))
    return Response(svg, media_type="image/svg+xml")


@app.get("/icon-{size:int}.png")
def icon_png(size: int):
    f = THEMED_ICONS / f"icon-{size}.png"
    if not f.exists():
        f = STATIC / f"icon-{size}.png"
    if not f.exists():
        raise HTTPException(404)
    return FileResponse(f)


# ---------- ステータス ----------

# ---------- Claudeの利用枠（/usage相当） ----------
# 取得はしない。Keychainのトークンを触る取得スクリプト（statusline-usage-fetch.sh）は
# ユーザーが設置・実行する運用なので、このサーバーはそのキャッシュを読むだけにする。
# 読むだけなので値が古いことがある。最終更新時刻を必ず一緒に返し、画面で明示する
USAGE_CACHE = Path(os.path.expanduser(CONFIG["usage_cache"]))
USAGE_STALE_SECS = 600      # これを超えたら「古い可能性」を立てる
USAGE_LABELS = {"session": "現在のセッション", "weekly_all": "今週（すべてのモデル）",
                "five_hour": "現在のセッション", "seven_day": "今週（すべてのモデル）"}


def _usage_rows(data: dict) -> list[dict]:
    """キャッシュを画面に出せる形へ整える。
    limits[] が本体（session / weekly_all / weekly_scoped=モデル別）。
    古いキャッシュには limits[] が無いことがあるので five_hour / seven_day で補う"""
    rows = []
    for lim in data.get("limits") or []:
        if not isinstance(lim, dict) or lim.get("percent") is None:
            continue
        kind = lim.get("kind") or ""
        model = (((lim.get("scope") or {}).get("model") or {}).get("display_name") or "")
        label = USAGE_LABELS.get(kind) or (f"今週（{model}）" if model else kind)
        rows.append({"key": f"{kind}:{model}" if model else kind, "label": label,
                     "percent": round(float(lim["percent"])),
                     "resets_at": lim.get("resets_at") or "",
                     "severity": lim.get("severity") or "", "active": bool(lim.get("is_active"))})
    if not rows:
        for key in ("five_hour", "seven_day"):
            d = data.get(key)
            if isinstance(d, dict) and d.get("utilization") is not None:
                rows.append({"key": key, "label": USAGE_LABELS[key],
                             "percent": round(float(d["utilization"])),
                             "resets_at": d.get("resets_at") or "",
                             "severity": "", "active": False})
    return rows


def _usage_spend(data: dict) -> dict | None:
    """追加使用（usage credits）の枠。使ったことが無いアカウントでは出さない"""
    sp = data.get("spend")
    if not isinstance(sp, dict) or sp.get("percent") is None:
        return None
    def money(m):
        if not isinstance(m, dict) or m.get("amount_minor") is None:
            return None
        return m["amount_minor"] / (10 ** m.get("exponent", 2))
    used, limit = money(sp.get("used")), money(sp.get("limit"))
    if used is None and limit is None:
        return None
    return {"label": "追加使用（usage credits）", "percent": round(float(sp["percent"])),
            "used": used, "limit": limit,
            "currency": (sp.get("used") or {}).get("currency") or "USD",
            "severity": sp.get("severity") or "", "enabled": bool(sp.get("enabled"))}


@app.get("/api/usage")
def api_usage():
    """Claudeの利用枠。キャッシュを読んで返すだけの読み取り専用"""
    import time
    try:
        st = USAGE_CACHE.stat()
        data = json.loads(USAGE_CACHE.read_text())
    except FileNotFoundError:
        return {"ok": False, "reason": "no_cache", "path": str(USAGE_CACHE),
                "limits": [], "spend": None}
    except (OSError, ValueError):
        return {"ok": False, "reason": "unreadable", "path": str(USAGE_CACHE),
                "limits": [], "spend": None}
    if not isinstance(data, dict):
        return {"ok": False, "reason": "unreadable", "path": str(USAGE_CACHE),
                "limits": [], "spend": None}
    age = max(0, int(time.time() - st.st_mtime))
    return {"ok": True,
            "updated": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            "age_secs": age, "stale": age > USAGE_STALE_SECS,
            "limits": _usage_rows(data), "spend": _usage_spend(data)}


@app.get("/api/status")
def status():
    # launchdジョブ状態（launchctl list: PID\t終了コード\tラベル）
    jobs = []
    listed = {}
    for line in run(["launchctl", "list"]).splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[2].startswith(JOBS_PREFIX):
            listed[parts[2]] = {"pid": parts[0], "exit": parts[1]}
    for plist in sorted((HOME / "Library" / "LaunchAgents").glob(f"{JOBS_PREFIX}*.plist")):
        label = plist.stem
        st = listed.get(label, {})
        jobs.append({
            "label": label,
            "name": JOB_NAMES.get(label)
                or DEFAULT_JOB_NAMES.get(label.removeprefix(JOBS_PREFIX), ""),
            "loaded": label in listed,
            "running": st.get("pid", "-") != "-",
            "last_exit": st.get("exit"),
            "runnable": label in RUNNABLE_JOBS,
        })

    # ネットワーク判定（tether-release.shと同じロジック）
    gw = ""
    gwif = ""
    for line in run(["route", "-n", "get", "default"]).splitlines():
        if "gateway:" in line:
            gw = line.split(":")[1].strip()
        if "interface:" in line:
            gwif = line.split(":")[1].strip()
    if gw in ("172.20.10.1", "192.0.0.1") and gwif == "en0":
        net = "テザリング中"
    elif gw or gwif:
        # ppp等のポイントツーポイント接続はgateway行を持たずinterface行のみ返す
        net = "通常回線"
    else:
        net = "オフライン"
    ip = run(["ipconfig", "getifaddr", "en0"])
    # 接続中のネットワーク名。macOS 26はCLIからのSSID取得を全面的に秘匿するため、
    # ゲートウェイMAC→表示名の対応表（network-names.json）で出す
    ssid = ""
    if gw:
        mac = ""
        m = re.search(r"at ([0-9a-f:]{11,17})", run(["arp", "-n", gw]))
        if m:
            mac = m.group(1)
        try:
            names = json.loads((BASE / "network-names.json").read_text())
        except Exception:
            names = {}
        if mac:
            # テザリング時のゲートウェイはスマホ本体。MAC未登録でも種別は出す
            default = "テザリング" if net == "テザリング中" else f"Wi-Fi ({mac[-8:]})"
            ssid = names.get(mac) or default

    # Macのバッテリー（テザリング運用時=外出・停電時の残量監視用）
    battery = None
    m = re.search(r"(\d+)%; (\w[\w ]*?);", run(["pmset", "-g", "batt"]))
    if m:
        battery = {"percent": int(m.group(1)), "charging": m.group(2) != "discharging"}

    return {
        "time": datetime.datetime.now().strftime("%m/%d %H:%M"),
        "network": {"kind": net, "gateway": gw, "interface": gwif, "ip": ip, "ssid": ssid},
        "battery": battery,
        "jobs": jobs,
        "boot_id": BOOT_ID,
        "update_behind": UPDATE_STATE["behind"],
        # Codexが入っていないマシンでは選択肢と利用枠の表示を出さない
        "codex_available": _codex_available(),
    }


class NetNameReq(BaseModel):
    name: str


@app.post("/api/network/name")
def set_network_name(req: NetNameReq):
    """現在接続中のネットワークの表示名を登録する（ゲートウェイMAC→名前の対応表）"""
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "名前が空です")
    gw = ""
    for line in run(["route", "-n", "get", "default"]).splitlines():
        if "gateway:" in line:
            gw = line.split(":", 1)[1].strip()
    m = re.search(r"at ([0-9a-f:]{11,17})", run(["arp", "-n", gw])) if gw else None
    if not m:
        raise HTTPException(500, "ゲートウェイのMACアドレスを特定できません（オフライン？）")
    f = BASE / "network-names.json"
    try:
        names = json.loads(f.read_text())
    except Exception:
        names = {}
    names[m.group(1)] = name
    _write_json(f, names, newline=True)
    return {"ok": True, "mac": m.group(1), "name": name}


class JobReq(BaseModel):
    label: str


@app.post("/api/jobs/run")
def run_job(req: JobReq):
    if req.label not in RUNNABLE_JOBS:
        raise HTTPException(400, "許可されていないジョブです")
    out = run(["launchctl", "kickstart", f"gui/{os.getuid()}/{req.label}"])
    return {"ok": True, "output": out}


# ---------- VPN（macOSのネットワーク接続サービス。config.jsonで定義） ----------

@app.get("/api/vpn")
def vpn_status():
    vpns = []
    for name in VPN_SERVICES:
        st = run(["scutil", "--nc", "status", name]).splitlines()
        vpns.append({"name": name, "connected": bool(st) and st[0] == "Connected"})
    return {"vpns": vpns}


class VpnReq(BaseModel):
    name: str
    action: str  # start | stop


@app.post("/api/vpn")
def vpn_ctl(req: VpnReq):
    if req.name not in VPN_SERVICES:
        raise HTTPException(400, "不明なVPNサービス")
    if req.action not in ("start", "stop"):
        raise HTTPException(400, "不正なaction")
    # scutil --nc start はKeychain参照の関係で失敗する（実機確認）。networksetupを使う
    cmd = "-connectpppoeservice" if req.action == "start" else "-disconnectpppoeservice"
    run(["networksetup", cmd, req.name])
    return {"ok": True}


class TetherReq(BaseModel):
    mode: str  # on = テザリングへ切り替え / off = 既知Wi-Fiへ復帰


@app.post("/api/network/tether")
def tether(req: TetherReq):
    # 実行中はTailscale経路も数十秒切れるため、応答は先に返しバックグラウンドで実施。
    if req.mode == "on":
        # network-watch.shの直接接続と同じ: .tether-ssid（1行目=SSID, 2行目=パスワード）へ接続。
        # スマホ側でインターネット共有の「ほかの人の参加を許可」がオンである必要がある。
        ssid_file = BASE / ".tether-ssid"
        if not ssid_file.exists() or not ssid_file.read_text().strip():
            raise HTTPException(500, ".tether-ssid が未設定です（1行目=SSID, 2行目=パスワード）")
        lines = ssid_file.read_text().splitlines()
        ssid = lines[0].strip()
        password = lines[1].strip() if len(lines) > 1 else ""
        subprocess.Popen(["networksetup", "-setairportnetwork", "en0", ssid, password])
        return {"ok": True, "note": f"テザリング（{ssid}）へ切り替え中。20秒ほどで接続されます"}
    if req.mode == "off":
        # tether-release.shと同じ操作: Wi-Fi電源再投入→macOSの自動接続が既知Wi-Fiを優先。
        subprocess.Popen(
            ["/bin/bash", "-c",
             "networksetup -setairportpower en0 off; sleep 3; networksetup -setairportpower en0 on"])
        return {"ok": True, "note": "Wi-Fiを再投入しました。30秒ほどで既知Wi-Fiに再接続されます"}
    raise HTTPException(400, "modeはon/offのいずれか")


# ---------- ターミナル ----------
# tmuxは切断保護の裏方（UIには「端末」としてのみ見せる）。画面はttyd(/term)が担当。

TERM_KEYS = {
    "esc": "Escape", "tab": "Tab", "enter": "Enter",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    # spaceはダイアログのチェックボックス切替に使う（auto modeセットアップ等）
    "space": "Space",
    "ctrl-c": "C-c", "ctrl-d": "C-d", "bspace": "BSpace",
    # ctrl-u は入力欄の消去。届かなかった送信を送り直す前に、Claude Codeの
    # 入力欄へ残ったままの文を消すのに使う（消さずに送ると同じ文が二重に並ぶ）
    "ctrl-u": "C-u",
    # iOS アプリのキーボードの ⇧⇥（Claude Code の許可モードの切り替え。合格条件 275）
    "btab": "BTab",
}


def _term_key(k: str | None) -> str | None:
    """TERM_KEYS に加えて ctrl-a〜z・alt-a〜z を tmux のキー名（C-x / M-x）にする。
    iOS アプリのキーボードの ⌃・⌥ は次の 1 キーに効き、その組み合わせをそのまま送る（合格条件 275・277）"""
    if k in TERM_KEYS:
        return TERM_KEYS[k]
    m = re.fullmatch(r"(ctrl|alt)-([a-z])", k or "")
    if m:
        return ("C-" if m.group(1) == "ctrl" else "M-") + m.group(2)
    return None
# スクロールはtmuxのcopy-modeで行うためsend-keysとは別経路
COPY_KEYS = {"pgup", "pgdn", "copy-exit", "wheel-up", "wheel-down"}
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


@app.get("/api/term/sessions")
def term_sessions():
    # pane_current_commandはプロセス名が化けることがあるため作業ディレクトリを表示する
    out = run([TMUX, "list-sessions", "-F",
               "#{session_name}\t#{pane_current_path}"])
    sessions = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and not _session_hidden(parts[0]) and parts[0] != MODELS_SCAN_SESSION:
            path = parts[1].replace(str(HOME), "~") if parts[1] else ""
            sessions.append({"name": parts[0], "path": path})
    return {"sessions": sessions}


class TermNew(BaseModel):
    dir: str = ""       # DIRSのキー（PWA）。path があれば path を使う
    path: str | None = None  # 開始フォルダ（~/… 。iOS の最近のフォルダ・フォルダを選ぶシート。条件 355）
    claude: bool = True  # legacy clients
    provider: str | None = None  # claude / codex / shell
    # 起動するモデル（claude --model）。前はアプリ・PWAが起動後に「/model …」とEnterを送っていたが、
    # 信頼の確認画面が出ている間に届くとEnterが「No, exit」を確定してClaudeが終わり、
    # 届いた場合も/modelはその会話でなくMacの既定のモデル（~/.claude/settings.json）を書き換えていた
    model: str | None = None


# モデルの名前（opus・fable・sonnet[1m]・claude-opus-5-5 など）。シェルに渡すので字を限る
MODEL_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,63}$")


def _auto_session_name(base: str) -> str:
    # tmuxセッション名は固定の自動命名（dirキー, dirキー-2, …）。ユーザーには見せ名（概要）が主
    base = re.sub(r"[^A-Za-z0-9_-]", "", base)[:24] or "work"
    existing = set(run([TMUX, "list-sessions", "-F", "#{session_name}"]).splitlines())
    if base not in existing:
        return base
    n = 2
    while f"{base}-{n}" in existing:
        n += 1
    return f"{base}-{n}"


def _forget_session_name(name: str) -> None:
    """名前は使い回す（閉じた home-4 の次の会話も home-4）。前に同じ名前だった会話の見せ名・通知の状態・未読を新しい会話に持ち越さない
    （iOS 合格条件 349。
    Mac の端末で閉じた会話は /api/term/kill を通らないので、見せ名が残っていた）"""
    titles = _load_titles()
    if name in titles:
        titles.pop(name)
        _write_json(TITLES_FILE, titles)
    for d in (_term_watch, _ask_pane_cache, _parked_jobs, _last_view):
        d.pop(name, None)
    try:
        with _JSON_LOCK:
            unread_mod.mark_viewed(UNREAD_FILE, name)   # 未読から外す（前の会話の通知の残り）
    except Exception as e:   # 未読の片付けは補助。作るのは止めない
        print(f"[term-new] 未読を片付けられません: {e!r}", flush=True)


def _spawn_session(name: str, cwd: Path, claude: bool = True, provider: str | None = None,
                   model: str | None = None, prompt_file: Path | None = None):
    import shlex
    provider = provider or ("claude" if claude else "shell")
    if provider not in ("claude", "codex", "shell"):
        raise HTTPException(400, "不正なエージェント")
    if provider == "codex" and codex_sessions is None:
        raise HTTPException(400, "このサーバは Codex に対応していません")
    binary = CODEX_BIN if provider == "codex" else CLAUDE_BIN
    _forget_banner(name)   # 同じ名前の前のエージェントの案内を捨てる（レビュー 59）
    if provider != "shell" and not (shutil.which(binary) or (Path(binary).is_file() and os.access(binary, os.X_OK))):
        raise HTTPException(400, f"{provider} がインストールされていません")
    r = subprocess.run([TMUX, "new-session", "-d", "-s", name, "-c", str(cwd)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise HTTPException(500, f"tmux起動に失敗: {r.stderr.strip()}")
    run([TMUX, "set-option", "-t", _tgt(name), "mouse", "off"])
    run([TMUX, "set-option", "-t", _tgt(name), "history-limit", "10000"])
    if provider == "shell":
        # Remote Code が作ったシェルの印。一覧に出し、長いコマンドの終わりを知らせる（_shell_sessions）。印の無い tmux のセッションは出さない
        run([TMUX, "set-option", "-t", _tgt(name), "@rc_provider", "shell"])
    if provider != "shell":
        # シェル経由で起動する（ユーザーのPATH・プロファイルを通す）
        cmd = shlex.quote(binary)
        if provider == "claude" and model:
            cmd += " --model " + shlex.quote(model)
        if provider == "claude" and prompt_file:
            # 最初の発言をファイルから渡す（提案の会話。suggest.py）。文に改行や引用符があっても崩れないよう、シェルに読ませる
            cmd += ' "$(cat ' + shlex.quote(str(prompt_file)) + ')"'
        run([TMUX, "send-keys", "-t", _tgt(name), "-l", "--", cmd])
        run([TMUX, "send-keys", "-t", _tgt(name), "Enter"])


@app.post("/api/term/new")
def term_new(req: TermNew):
    """新しいtmuxセッションをMac内に作り、対話型Claude Codeを起動する。
    以降の表示・入力は既存のtmuxチャットビュー（claude-sessions/claude-log/send）が担う。
    Macのターミナルからも `tmux attach -t <名前>` で同じ画面に入れる。"""
    if req.path:
        cwd = _usable_dir(Path(req.path.strip()))
        if cwd is None:
            raise HTTPException(400, f"ホームの下にある、隠しでないフォルダだけ開始できます: {req.path}")
        base = cwd.name or "home"   # 会話の名前はフォルダの名前から（条件 355）
    elif req.dir in DIRS:
        cwd, base = DIRS[req.dir], req.dir
    else:
        raise HTTPException(400, "不正なディレクトリ")
    model = (req.model or "").strip()
    if model == "default":
        model = ""
    if model and not MODEL_ARG_RE.match(model):
        raise HTTPException(400, "不正なモデル")
    name = _auto_session_name(base)
    _forget_session_name(name)
    _spawn_session(name, cwd, req.claude, req.provider, model=model or None)
    # model: 起動の引数で付けたモデル。これがあればクライアントは/modelを送らない（古いサーバは返さない）
    return {"ok": True, "name": name, "model": model or None}


# ---------- 開発（Remote Code自身をRemote Code内のClaudeで育てる） ----------

@app.post("/api/dev/session")
def dev_session():
    """Remote Codeリポジトリを作業ディレクトリにClaudeを起動する（拡張の自己開発用）。
    書き方の作法はリポジトリのCLAUDE.md / EXTENSIONS.mdがClaudeに伝える"""
    name = _auto_session_name("remotecode")
    _forget_session_name(name)   # 349
    _spawn_session(name, BASE)
    return {"ok": True, "name": name}


# ---------- 使用可能モデルの検出 ----------
# 機械可読の公式インターフェースが無いため、使い捨てtmuxセッションでclaudeを起動し
# /model メニューの画面出力をパースする（壊れやすいのでフォールバック必須）。
# 取得結果は .models-cache.json にキャッシュし、サーバー起動ごとに裏で更新する

MODELS_CACHE = BASE / ".models-cache.json"
MODELS_SCAN_SESSION = "remotecode-modelscan"  # セッション一覧からは除外する
MODELS_FALLBACK = [
    {"value": "opus", "label": "Opus", "ctx": 200_000},
    {"value": "fable", "label": "Fable", "ctx": 1_000_000},
    {"value": "sonnet", "label": "Sonnet", "ctx": 200_000},
    {"value": "haiku", "label": "Haiku", "ctx": 200_000},
]


def _parse_model_menu(pane: str) -> list:
    """/modelメニューの「1. 名前   説明…」行からモデル一覧を組み立てる。
    説明は次行に折り返すことがあるため、番号行に続く行も同じモデルの説明として扱う"""
    models = []
    cur = None
    for line in pane.splitlines():
        # 行頭の印: ❯=選択中、↓↑=まだ続きがある（画面に収まらないとき）
        m = re.match(r"\s*(?:[❯↓↑]\s*)?\d+\.\s+(\S.*?)\s*$", line)
        if m:
            label = re.split(r"\s{2,}|·", m.group(1))[0].strip()
            label = re.sub(r"\s*[✔✓]\s*$", "", label)  # 現在モデルのチェック印を除去
            value = re.sub(r"[^a-z0-9-]", "", label.split()[0].lower())
            cur = None
            if value and not any(x["value"] == value for x in models):
                cur = {"value": value, "label": label, "text": line}
                models.append(cur)
        elif cur and line.strip() and not re.match(r"\s*(Use /|Enter to|[◐◑◒◓])", line):
            cur["text"] += " " + line.strip()  # 折り返した説明を連結
        else:
            cur = None
    for x in models:
        # コンテキスト上限: メニューの「1M」表記を優先。Fableはメニューに表記が
        # 無いが1Mであることが既知のため補完する
        text = x.pop("text")
        x["ctx"] = 1_000_000 if (re.search(r"1M|\[1m\]", text, re.I)
                                 or "fable" in x["value"]) else 200_000
    return models


def _detect_models():
    import time
    name = MODELS_SCAN_SESSION
    try:
        run([TMUX, "kill-session", "-t", _tgt(name)], quiet=True)  # 無くて当然
        _spawn_session(name, BASE)
        # 既定の80x24ではメニューが3件目で切れる（残りは「… +N models」に畳まれる）
        run([TMUX, "resize-window", "-t", _tgt(name), "-x", "160", "-y", "60"])
        # claudeの入力プロンプトが出るまで待つ（初回の信頼確認等で出ない場合は諦める）
        for _ in range(30):
            time.sleep(1)
            if "❯" in run([TMUX, "capture-pane", "-p", "-t", _tgt(name)]):
                break
        else:
            return
        run([TMUX, "send-keys", "-t", _tgt(name), "-l", "--", "/model"])
        time.sleep(1.5)
        run([TMUX, "send-keys", "-t", _tgt(name), "Enter"])
        time.sleep(2.5)
        models = _parse_model_menu(run([TMUX, "capture-pane", "-p", "-t", _tgt(name)]))
        if len(models) >= 2:  # 1件以下はパース失敗とみなし前回キャッシュを保持
            _write_json(MODELS_CACHE, models)
    finally:
        run([TMUX, "kill-session", "-t", _tgt(name)])


def get_models() -> list:
    try:
        models = json.loads(MODELS_CACHE.read_text())
        if len(models) >= 2:
            return models
    except Exception:
        pass
    return MODELS_FALLBACK


# 起動の案内（ターミナルの起動時のカニとバージョン・モデル・作業フォルダ）。iOS アプリの会話画面のログの先頭に描く（remotecode-ios 合格条件 259・323）。
# 会話ログ（JSONL）ができる前はモデルが取れないので、tmux の画面に出ている案内から拾う。Anthropic が起動の絵をアニメーションにすることが
# あるので、呼ばれるたびに画面を読み直して今の絵を返す（323。前は会話ごとに最初の 1 回をずっと覚えていて、動きに付いていけなかった）。
# _BANNERS は最後に読めた値。案内が画面から流れて見えなくなった後や、絵が崩れて読めたときにこれを返す
_BANNERS: dict = {}
_BANNER_HEAD_RE = re.compile(r"Claude Code(?: v(\S+))?")
_BANNER_VER_RE = re.compile(r"v(\d\S*)")
_BANNER_ART_CHARS = frozenset(chr(c) for c in range(0x2580, 0x25A0))   # ブロック要素（▀▄█▌▐▖▗▘▝▙▛▜▟▚▞▂ など）
_BANNER_ART_ROWS = 3   # 起動の絵の行数（2.1.322・2.1.323 とも 3 行。そろわない絵は返さない）


def _banner_art_ok(s: str) -> bool:
    """絵の字（ブロック要素）が 1 つ以上あり、ほかは空白だけ"""
    return any(ch in _BANNER_ART_CHARS for ch in s) and all(ch == " " or ch in _BANNER_ART_CHARS for ch in s)


def _banner_model(ls: list) -> str:
    """モデルとプランの行をつなぐ。幅が広いと「Opus 5.5 with xhigh effort · Claude Ultra」の 1 行。狭いとモデルとプランが別の行になって
    「 · 」が画面から消え、さらに狭いと単語の途中の空白で折り返す（幅 22: Opus 5.5／with xhigh…／Claude／Ultra）。
    プランは「Claude」か「API」で始まる最後の行から（無ければ最後の行）として「 · 」を戻す（323）"""
    if len(ls) <= 1 or any("·" in t for t in ls):
        return " ".join(ls)
    k = max((n for n in range(1, len(ls)) if ls[n].split(" ")[0] in ("Claude", "API")), default=len(ls) - 1)
    return " ".join(ls[:k]) + " · " + " ".join(ls[k:])


def _parse_banner(text: str):
    """tmux の画面の文字から起動の案内 {art, version, model, cwd} を拾う。無ければ None。絵がそろわなければ art は None。
    画面の並び（2.1.323 で確かめた）: 左に絵（幅 9）、空白 2 つ、右の列に「Claude Code vX」・モデル（· プラン）・作業フォルダ。
    窓の幅が狭いと右の列が折り返して 4〜8 行になり、絵はその列の縦の真ん中に来る（幅 45 では「Claude Code v」の行が絵の 1 行上、
    幅 30 では「Claude Code」と「v2.1.323」が 2 行）。そのため「Claude Code」の行の位置からでなく、右の列のまとまりの中で
    絵の字が並ぶ行を探し、続いた 3 行のときだけ絵とする（323。前は「Claude Code v」の行から 3 行を絵としていて、幅 45・36 で足の行が抜けた）。
    行の先頭の空白は絵の一部なので削らない（レビュー 59）。同じ形が画面に 2 つあれば上のもの（/clear と窓の幅の変更では Claude Code が
    画面の履歴ごと描き直すので、本物は 1 つ。下にあるのは会話の中に写した文字）"""
    lines = [l.rstrip() for l in text.splitlines()]

    def left_ok(l: str, col: int) -> bool:   # 右の列の行の左側は、空白か絵の字だけ
        return l[:col].strip() == "" or _banner_art_ok(l[:col])

    partial = None
    for i, line in enumerate(lines):
        col = line.find("Claude Code")
        if col < 2 or line[col - 1] != " " or not left_ok(line, col):
            continue
        m = _BANNER_HEAD_RE.fullmatch(line[col:])
        if not m:
            continue   # 案内でない行（画面に出た「Claude Code」の文字）
        # 右の列のまとまり: 「Claude Code」と同じ位置から字が始まり、左側が空白か絵の字の行が続く間
        j = i
        while j < len(lines) and j - i < 12:
            l = lines[j]
            if len(l) <= col or l[col] == " " or l[col - 1] != " " or not left_ok(l, col):
                break
            j += 1
        texts = [lines[k][col:] for k in range(i + 1, j)]
        version = m.group(1)
        if version is None:   # 幅 30 以下: 「Claude Code」と「vX」が 2 行に分かれる
            vm = _BANNER_VER_RE.fullmatch(texts[0]) if texts else None
            if not vm:
                continue
            version, texts = vm.group(1), texts[1:]
        if not texts:
            continue
        # 絵の行: まとまりの中で左側に絵の字がある行。絵が右の列より背の高い形に替わったときのため、まとまりの上下に続く絵だけの行も数える
        rows = [k for k in range(i, j) if lines[k][:col].strip()]
        if rows:
            k = rows[0] - 1
            while k >= 0 and _banner_art_ok(lines[k][:col]) and not lines[k][col:].strip():
                rows.insert(0, k)
                k -= 1
            k = rows[-1] + 1
            while k < len(lines) and _banner_art_ok(lines[k][:col]) and not lines[k][col:].strip():
                rows.append(k)
                k += 1
        art = None
        if len(rows) == _BANNER_ART_ROWS and rows[-1] - rows[0] == _BANNER_ART_ROWS - 1:
            art = [lines[k][:col].rstrip() for k in rows]
        # 作業フォルダは ~ か / で始まる行から。狭い幅で折り返した続き（~/projects/ ＋ home）はそのままつなぐ（レビュー 59）。
        # 作業フォルダの行が無いまとまりは案内として扱わない（tmux が長い行を折り返して右の列が途中で切れた形など）
        ci = next((n for n, t in enumerate(texts) if t.startswith(("~", "/"))), None)
        if ci is None:
            continue
        cwd = "".join(texts[ci:])
        model = _banner_model(texts[:ci])
        b = {"art": art, "version": version, "model": model, "cwd": cwd}
        if art:
            return b
        partial = partial or b
    return partial


def _pane_banner(session: str):
    """tmux の画面から起動の案内を読み直して返す（呼ばれるたびに読む。capture-pane 1 回、5ms ほど）。
    読めなければ最後に読めた値（案内が流れて見えなくなった後もこれで返す）。字は読めたが絵がそろわないとき（描き直しの途中など）は、
    最後に読めた絵を使い、それも無ければ art を None で返す（アプリが既定の絵を描く）。合格条件 323。
    行の先頭の空白は絵の一部なので削らない（run() は前後の空白を削るので使わない。カニの頭が 1 字左へずれた。レビュー 59）"""
    last = _BANNERS.get(session)
    try:
        r = subprocess.run([TMUX, "capture-pane", "-p", "-S", "-300", "-t", _tgt(session)],
                           capture_output=True, text=True, timeout=5)
        b = _parse_banner(r.stdout) if r.returncode == 0 else None
    except Exception:
        b = None
    if b is None:
        return last
    if b["art"] is None and last and last.get("art"):
        b = {**b, "art": last["art"]}
    _BANNERS[session] = b
    return b


def _forget_banner(name: str):
    """同じ名前で作り直したエージェントに前の案内を出さないよう、作る・閉じるときに忘れる（レビュー 59）"""
    _BANNERS.pop(name, None)


def get_default_model() -> str:
    """新規セッションが実際に使うデフォルトモデル（~/.claude/settings.json の model）。
    未設定・読めない場合は "default"（Claude Code 側の既定。モデルの一覧の「Default (recommended)」）"""
    try:
        s = json.loads((Path.home() / ".claude" / "settings.json").read_text())
        # 設定に model が無いとき、新しいセッションは一覧の「Default (recommended)」（値 default）を使う。
        # 空を返すとアプリのモデルの一覧に「（既定）」が付かず、Default を選ぶと /model default を送っていた
        return s.get("model") or "default"
    except Exception:
        return "default"


@app.get("/api/claude/models")
def claude_models():
    return {"models": get_models(), "default": get_default_model()}


@app.on_event("startup")
def start_models_scan():
    threading.Thread(target=_detect_models, daemon=True).start()


# ---------- アップデート（リポジトリの新コミット検知と適用） ----------

UPDATE_STATE = {"behind": 0, "checked": "", "notified": ""}
UPDATE_STATE_FILE = BASE / ".update-state.json"   # scripts/update-apply.sh が書く（更新の結果）


def _upstream() -> str:
    """取り元のブランチ（配る Mac は公開リポジトリの origin/main、開発の Mac は origin/master）"""
    return run(["git", "-C", str(BASE), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], quiet=True) \
        or "origin/master"


def _update_check():
    run(["git", "-C", str(BASE), "fetch", "--quiet"], timeout=30)
    up = _upstream()
    out = run(["git", "-C", str(BASE), "rev-list", "--count", f"HEAD..{up}"])
    try:
        UPDATE_STATE["behind"] = int(out)
    except ValueError:
        pass  # オフライン等でfetch失敗時は前回値を保持
    UPDATE_STATE["checked"] = datetime.datetime.now().strftime("%H:%M")
    # 新しい更新を見つけたら 1 回だけ知らせる（取り元の同じコミットでは鳴らさない。工程表 4-5）
    tip = run(["git", "-C", str(BASE), "rev-parse", "--short", up], quiet=True)
    if UPDATE_STATE["behind"] > 0 and tip and tip != UPDATE_STATE["notified"] and CONFIG.get("update_notify", True):
        UPDATE_STATE["notified"] = tip
        try:
            push_send({"title": "サーバーの更新があります", "kind": "更新",
                       "body": f"{UPDATE_STATE['behind']} 件の変更があります。アプリの「サーバーを更新」から取り込めます",
                       "url": "/", "tag": "server-update"})
        except Exception as e:
            print(f"[update] 知らせに失敗: {e!r}", flush=True)


def _update_check_loop():
    import time
    while True:
        try:
            _update_check()
        except Exception:
            pass
        time.sleep(1800)


@app.on_event("startup")
def start_update_check():
    threading.Thread(target=_update_check_loop, daemon=True).start()


@app.post("/api/update/check")
def update_check():
    """手動の更新確認。fetchしてorigin/masterとの差分を返す（設定画面用）"""
    _update_check()
    cur = run(["git", "-C", str(BASE), "log", "-1", "--format=%h %s"])
    news = run(["git", "-C", str(BASE), "log", "--format=%h %s", f"HEAD..{_upstream()}"])
    return {"behind": UPDATE_STATE["behind"], "checked": UPDATE_STATE["checked"],
            "current": cur, "commits": [l for l in news.splitlines() if l][:10],
            "version": SERVER_VERSION["version"], "last": _update_last()}


def _update_last() -> dict | None:
    try:
        return json.loads(UPDATE_STATE_FILE.read_text())
    except (OSError, ValueError):
        return None


@app.get("/api/update/status")
def update_status():
    """更新の結果（scripts/update-apply.sh が書く）。state: running・done・rolled_back・failed"""
    return {"last": _update_last(), "behind": UPDATE_STATE["behind"], "checked": UPDATE_STATE["checked"],
            "version": SERVER_VERSION["version"], "commit": SERVER_VERSION["commit"]}


@app.post("/api/update/apply")
def update_apply():
    """更新を取り込み、再起動して確かめ、落ちたら前のコミットに戻す（scripts/update-apply.sh を、このサーバの外のプロセスで起こす）。
    すぐ返る。結果は /api/update/status。サーバは途中で再起動する（アプリは boot_id の変化で分かる）"""
    lock = BASE / ".update.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 900:
        raise HTTPException(409, "更新を実行中です")
    # 補助はこのサーバの子にしない。サーバの子にすると、補助がサーバを再起動したときに launchd が一緒に止めることがある
    # （2026-12-01 の試しで、戻す途中の補助が止まった）。launchd の別のジョブとして 1 回だけ起こす
    import hashlib
    label = "com.remotecode.update." + hashlib.sha1(str(BASE).encode()).hexdigest()[:8]
    plist = BASE / ".update-job.plist"
    import plistlib
    plist.write_bytes(plistlib.dumps({
        "Label": label, "ProgramArguments": ["/bin/bash", str(BASE / "scripts" / "update-apply.sh")],
        "WorkingDirectory": str(BASE), "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"), "LANG": "ja_JP.UTF-8"},
        "StandardOutPath": str(BASE / "update.log"), "StandardErrorPath": str(BASE / "update.log"),
    }))
    _write_json(UPDATE_STATE_FILE, {"state": "running", "detail": "始めます", "from": SERVER_VERSION["commit"], "to": "",
                                    "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")})
    dom = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{dom}/{label}"], capture_output=True, timeout=15)
    r = subprocess.run(["launchctl", "bootstrap", dom, str(plist)], capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        _write_json(UPDATE_STATE_FILE, {"state": "failed", "detail": f"更新を始められません: {r.stderr.strip()[:200]}",
                                        "from": SERVER_VERSION["commit"], "to": "",
                                        "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")})
        raise HTTPException(500, "更新を始められません")
    UPDATE_STATE["behind"] = 0
    return {"ok": True, "started": True, "from": SERVER_VERSION["commit"]}


@app.post("/api/dev/restart")
def dev_restart():
    """サーバー自身を終了する（launchdのKeepAliveが即再起動する）。拡張の反映用。
    launchd外で手動起動している場合は単に終了するので、自分で再起動すること"""
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return {"ok": True}


# ---- 作業の見通し----
# セッション（tmux の名前）ごとに、工程の並び・進み具合・終わる見込みを持つ。書くのは bin/rc-progress（Claude と check.sh が呼ぶ）。
# 中身はそのまま返し、会話画面（claude-log）に progress として載せる。6 時間触られていない見通しは返さない
PROGRESS_FILE = BASE / "progress.json"
try:
    _progress: dict = json.loads(PROGRESS_FILE.read_text())
except Exception:
    _progress = {}


class ProgressSet(BaseModel):
    session: str
    progress: dict | None = None   # None で消す


@app.post("/api/progress")
def progress_set(req: ProgressSet):
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    if req.progress is None:
        _progress.pop(req.session, None)
    else:
        _progress[req.session] = {**req.progress, "updated": time.time()}
    try:
        PROGRESS_FILE.write_text(json.dumps(_progress, ensure_ascii=False))
    except Exception:
        pass
    return {"ok": True}


@app.get("/api/progress")
def progress_get(session: str):
    return {"progress": _progress_for(session)}


def _progress_for(session: str) -> dict | None:
    p = _progress.get(session)
    if not p or time.time() - p.get("updated", 0) > 6 * 3600:
        return None
    return p


# ---- カードの口（dist-api.md 7 章の 7-2・7-3、工程表 4-9）----
# 使う人のスクリプト・Claude Code のスキルが、会話（tmux のセッション）ごとにカードを置く。置けるのは Mac の中からだけ。
# iPhone はチェックを返し、ボタンで Mac に登録したコマンド（card-commands.json）を動かす。形の確かめと置き場は cards.py
CARDS = cards_mod.Store(BASE / "cards")
CARD_COMMANDS_FILE = BASE / "card-commands.json"
_card_running: set = set()
_card_run_lock = threading.Lock()


def _rc_local(request: Request) -> bool:
    return bool((request.scope.get("state", {}).get("rc_auth") or {}).get("local"))


def _card_error(status: int, detail: str, code: str = "") -> JSONResponse:
    return JSONResponse({"detail": detail, **({"code": code} if code else {})}, status_code=status)


class CardPut(BaseModel):
    session: str
    id: str
    card: dict | None = None   # None で消す


@app.post("/api/cards")
def cards_put(req: CardPut, request: Request):
    if not _rc_local(request):
        return _card_error(403, "カードを置けるのは Mac の中のスクリプトだけです", "local_only")
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    try:
        rev = CARDS.put(req.session, req.id, req.card)
    except cards_mod.CardError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "rev": rev}


@app.get("/api/cards")
def cards_get(session: str):
    if not SESSION_RE.match(session):
        raise HTTPException(400, "不正なセッション名")
    return CARDS.get(session)


class CardCheck(BaseModel):
    session: str
    card: str
    item: str
    checked: bool


@app.post("/api/cards/check")
def cards_check(req: CardCheck):
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    try:
        rev = CARDS.check(req.session, req.card, req.item, req.checked)
    except KeyError as e:
        raise HTTPException(404, e.args[0] if e.args else "ありません")
    except cards_mod.CardError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "rev": rev}


class CardRun(BaseModel):
    session: str
    card: str
    button: int


@app.post("/api/cards/run")
def cards_run(req: CardRun):
    """カードのボタンの command を、Mac の登録（card-commands.json）で引いて動かす。アプリはコマンドを送らない"""
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    c = CARDS.find(req.session, req.card)
    btns = (c or {}).get("buttons") or []
    if c is None or not 0 <= req.button < len(btns):
        raise HTTPException(404, "カードかボタンがありません")
    b = btns[req.button]
    if b.get("action") != "run":
        raise HTTPException(400, "Mac のコマンドを動かすボタンではありません")
    spec = cards_mod.load_commands(CARD_COMMANDS_FILE).get(b["command"])
    if spec is None:
        return _card_error(403, f"コマンド「{b['command']}」は、この Mac に登録していません", "not_registered")
    key = (req.session, req.card, req.button)
    with _card_run_lock:
        if key in _card_running:
            return _card_error(409, "このボタンのコマンドはまだ実行中です", "running")
        _card_running.add(key)
    try:
        return cards_mod.run_command(spec, {"RC_SESSION": req.session, "RC_CARD": req.card, "RC_BUTTON": str(req.button)}, BASE)
    finally:
        with _card_run_lock:
            _card_running.discard(key)


# ---- 資料のフォルダとページの値（dist-api.md 7 章の 7-4・7-5）----
# 本人の Mac: config の pages {dir, url}。share のサーバが返すので、このサーバは返さない。
# 配るサーバ: pages {dir, serve: true}。アプリで選んだフォルダを、このサーバが /share/ の下で返す（アクセストークンつき）
PAGE_VALUES = pages_mod.Values(BASE / "page-values")


def _pages_conf() -> dict:
    pg = CONFIG.get("pages") or {}
    d = Path(os.path.expanduser(pg["dir"])) if pg.get("dir") else None
    if d and pg.get("url") and not pg.get("serve"):
        return {"dir": d, "url": str(pg["url"]), "serve": False, "choose": False}
    return {"dir": d if d and d.is_dir() else None, "url": "/share/", "serve": True, "choose": True}


@app.get("/rc-page.js")
def rc_page_js():
    return Response(pages_mod.RC_PAGE_JS, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/share/{rel:path}")
def share_file(rel: str):
    pc = _pages_conf()
    if not (pc["serve"] and pc["dir"]):
        raise HTTPException(404, "資料のフォルダがありません")
    p = pages_mod.resolve(pc["dir"], rel)
    if p is None:
        raise HTTPException(404, "ページがありません")
    if p.name == "index.html" and rel and not rel.endswith("/") and not rel.endswith("index.html"):
        # フォルダを / なしで開いたら / 付きに回す（ページの中の相対の道を合わせる）
        return Response(status_code=307, headers={"Location": "/share/" + urllib.parse.quote(rel) + "/"})
    # 資料の置き場のページは、ページの値（/api/page-values）を同じオリジンで呼ぶので sandbox にしない（置き場は利用者が選んだフォルダ）
    return FileResponse(p, headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


class PagesDir(BaseModel):
    dir: str


@app.post("/api/pages/dir")
@_serialized
def pages_dir(req: PagesDir):
    if not _pages_conf()["choose"]:
        raise HTTPException(403, "この Mac の資料のフォルダは設定で決めてあります")
    try:
        d = pages_mod.choose_dir(HOME, req.dir)
    except ValueError as e:
        raise HTTPException(400, str(e))
    cfg = _cfg_for_update()
    cfg["pages"] = {"dir": _tilde(d), "serve": True}
    _write_json(BASE / "config.json", cfg, indent=2, newline=True)
    CONFIG["pages"] = cfg["pages"]
    _FEATURES_CACHE["value"] = None
    return {"ok": True, "dir": str(d)}


def _page_values_key(page: str) -> str:
    if not _pages_conf()["dir"]:
        raise HTTPException(404, "資料のフォルダがありません")
    key = pages_mod.page_key(page)
    if key is None:
        raise HTTPException(400, "page は資料のフォルダの中の相対パス")
    return key


@app.get("/api/page-values")
def page_values_get(page: str):
    return PAGE_VALUES.get(_page_values_key(page))


@app.put("/api/page-values")
async def page_values_put(page: str, request: Request):
    key = _page_values_key(page)
    if pages_mod.resolve(_pages_conf()["dir"], key) is None:
        raise HTTPException(404, "ページがありません")
    raw = await request.body()
    try:
        rev = PAGE_VALUES.set(key, raw)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "rev": rev}


class TermSend(BaseModel):
    session: str
    key: str | None = None    # TERM_KEYSのいずれか
    text: str | None = None   # そのまま入力する文字列（貼り付け用）
    # 真なら、Mac の画面に質問のダイアログ（AskUserQuestion）が出ているときだけ送る。出ていなければ 409（iOS 条件 325 の守り）。
    # iOS アプリの質問のカードの操作（tab・btab・数字・enter・up/down）が付ける。付けない古いアプリ・PWA は今までどおり
    ask: bool = False
    # どのボタンから来たか（iOS アプリが付ける。interrupt＝入力欄の横の「中断」・interrupt-confirmed＝送った直後の確かめで「中断」・
    # ask-cancel＝質問のカードの取り消し など）。send-debug.log の Esc・Enter の行に残す（iOS 条件 387: 送った直後の Esc の出どころ）
    src: str = ""


# 「再開した会話で送信しても届かない」報告の計測ログ（手元で再現しないため、
# 次に起きたときの状態を残す）。送信時点のペイン状態と対応JSONLを1行で追記する。
# 原因が確定したら撤去する
SEND_DEBUG_LOG = BASE / "send-debug.log"


def _send_debug(session: str, text: str) -> None:
    try:
        spinner, choice, dialog, limit, _login = _pane_state(session)
        pane = run([TMUX, "capture-pane", "-p", "-t", _tgt(session)])
        tail = [l.strip()[:60] for l in pane.rstrip().splitlines() if l.strip()][-3:]
        jsonl = next((s.get("jsonl") for s in _term_claude_sessions()
                      if s["name"] == session), None)
        rc_log.append_capped(SEND_DEBUG_LOG, json.dumps({
            "at": datetime.datetime.now().isoformat(timespec="seconds"),
            "session": session, "len": len(text),
            "jsonl": Path(jsonl).name[:8] if jsonl else None,
            "spinner": spinner, "choice": choice, "dialog": bool(dialog),
            "limit": (limit or {}).get("kind"), "pane_tail": tail,
        }, ensure_ascii=False))
    except Exception as e:      # 計測はサービスを止めない
        print(f"[send-debug] {e!r}")


def _key_debug(session: str, key: str, src: str = "") -> None:
    """取り消し（Esc）などのキーの送信を send-debug.log に 1 行残す（その時の選択待ち・ダイアログの有無つき）"""
    try:
        spinner, choice, dialog, limit, _login = _pane_state(session)
        rc_log.append_capped(SEND_DEBUG_LOG, json.dumps({"at": datetime.datetime.now().isoformat(timespec="seconds"), "session": session,
                                                         "key": key, "src": src[:40], "spinner": spinner, "choice": choice, "dialog": bool(dialog)},
                                                        ensure_ascii=False))
    except Exception as e:      # 計測はサービスを止めない
        print(f"[key-debug] {e!r}")


def _pane_app_scrolls(session: str) -> bool:
    """ペインのアプリが自分でスクロールする（全画面の表示か、マウスを受け取る）。copy-mode の中ならアプリでなく tmux が受ける"""
    out = run([TMUX, "display", "-p", "-t", _tgt(session), "#{pane_in_mode} #{alternate_on} #{mouse_any_flag}"], quiet=True).split()
    return len(out) == 3 and out[0] == "0" and (out[1] == "1" or out[2] == "1")


def _ask_dialog_open(session: str) -> bool:
    """Mac の画面（tmux のペイン）に質問のダイアログ（AskUserQuestion）がいま出ているか（iOS 条件 325 の守り）。
    質問のカードのキーが、答え終わって閉じた後の空の入力欄に届くと、btab は許可モードを替え、← は会話を裏の作業に移す。
    決め方: (1) いちばん下が質問のダイアログ: 下の 3 行に「Esc to cancel」（問いの画面の足の行）があるか、送信の画面
    （足の行が無く、いちばん下が「1. Submit answers」「2. Cancel」の選択肢の行）。閉じると入力欄と状態の行に戻る。
    (2) 最後の Claude の発言（⏺ の行）より下、40 行以内に、タブの行（☐/☒）か、AskUserQuestion にだけある行
    （「Chat about this」・送信の画面の「Ready to submit your answers?」「Submit answers」）がある。
    (3) 窓が低くタブの行が描かれないとき（iOS 条件 306・レビュー 101）は、選択肢の行（❯ 1. など）があり、
    この会話の画面から組み立てた問いを覚えている（_ask_pane_cache）ときも出ているとみなす。
    許可の確かめ（permission）は (1) と選択肢の行を持つが、(2) の行が無く覚えも無いので、出ていないとみなす"""
    lines = [ln for ln in run([TMUX, "capture-pane", "-p", "-t", _tgt(session)], quiet=True).splitlines() if ln.strip()]
    if not lines:
        return False
    # 足の行や選択肢の文は、端末の幅が狭いと折り返す（2026-11-26: iPhone のターミナルで開いていた会話で「… Esc to」「cancel」の 2 行になり、
    # 窓が出ていないと判定して質問のカードの答えを 5 回断った）。行をつなぎ、空白を除いて見る
    def flat(ls): return re.sub(r"\s+", "", "".join(ls))
    tail = lines[-3:]
    on_submit = "Submitanswers" in flat(tail) and bool(_ASK_OPT_RE.match(lines[-1]))
    if not on_submit and "Esctocancel" not in flat(tail):
        return False
    start = max((i + 1 for i, ln in enumerate(lines) if ln.lstrip().startswith("⏺")), default=0)
    block = lines[max(start, len(lines) - 40):]
    if any("☐" in ln or "☒" in ln for ln in block):
        return True
    text = flat(block)
    if any(s in text for s in ("Chataboutthis", "Readytosubmityouranswers", "Submitanswers")):
        return True
    return bool(_ask_pane_cache.get(session)) and any(_ASK_OPT_RE.match(ln) for ln in block)


def _ask_review_bottom(lines: list[str]) -> bool:
    """タブの行が見えないときの送信の画面の判定。窓の下の 8 行に「1. Submit answers」と「2. Cancel」の選択肢の行があるか。
    本文全体の文の一致は、会話の中で同じ文を書いたとき（2026-12-03 のこの直しの会話など）に取り違える"""
    tail = [ln for ln in lines if ln.strip()][-8:]
    return (any(re.match(r"^\s*❯?\s*1\.\s*Submit answers\s*$", ln) for ln in tail)
            and any(re.match(r"^\s*❯?\s*2\.\s*Cancel\s*$", ln) for ln in tail))


def _ask_screen_where(session: str) -> dict:
    """質問のダイアログのいまの画面。tab: 問いの番号・"submit"（送信の画面）・None（分からない）。
    meta: 今の問いの「Chat about this」「Type something」の行の番号（数字の文字）"""
    esc = run([TMUX, "capture-pane", "-p", "-e", "-t", _tgt(session)], quiet=True)
    esc_lines = esc.splitlines()
    lines = _SGR_RE.sub("", esc).splitlines()
    bar = max((i for i, ln in enumerate(lines) if "Submit" in ln and ("☐" in ln or "☒" in ln)), default=-1)
    if bar >= 0:
        body = lines[bar + 1:]
        tab = _ask_current_tab(esc_lines[bar]) if bar < len(esc_lines) else None
        if _ask_review_flat(re.sub(r"\s+", "", "".join(body))):
            tab = "submit"
    else:
        body = [ln for ln in lines if ln.strip()][-15:]
        tab = "submit" if _ask_review_bottom(lines) else None
    meta = {m.group(1) for m in map(_ASK_OPT_RE.match, body)
            if m and any(x in m.group(2) for x in _ASK_META_OPTS)}
    return {"tab": tab, "meta": meta}


def _ask_digit_refusal(where: dict, text: str) -> str | None:
    """質問のカードから来た数字を送ってはいけない画面なら理由（review・meta）。送ってよければ None"""
    t = (text or "").strip()
    if not re.fullmatch(r"[1-9]", t):
        return None
    if where["tab"] == "submit":
        return "review"
    if t in where["meta"]:
        return "meta"
    return None


@app.post("/api/term/send")
def term_send(req: TermSend):
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    if req.ask and (req.key or req.text) and req.key not in COPY_KEYS and not _ask_dialog_open(req.session):
        # 質問のカードの操作は、質問がもう閉じていたら送らない（iOS 条件 325 の守り。アプリは「質問はもう閉じていました」と知らせて取り直す）
        _key_debug(req.session, f"ask-refused:{req.key or 'text'}")
        raise HTTPException(409, "質問はもう閉じていました")
    if req.ask and (req.key or req.text) and req.key not in COPY_KEYS:
        # 質問のカードのキーは、送る直前の画面（今のタブ・送信の画面か）と一緒に残す（2026-12-03 の取り消しは、届いたキーが残っておらず追えなかった）
        where = _ask_screen_where(req.session)
        _key_debug(req.session, f"ask:{req.key or 'text=' + (req.text or '')[:4]}@{where['tab']}")
        refusal = _ask_digit_refusal(where, req.text) if req.text else None
        if refusal:
            # 送信の画面の数字は「1. Submit answers」「2. Cancel」に当たり、途中の送信か取り消しになる。
            # 「Chat about this」「Type something」の行の数字も質問を閉じる・自由入力に入る。カードはどちらも選ばないので、届いたら読み違い（409 でアプリが取り直す）
            _key_debug(req.session, f"ask-refused:{refusal}:{req.text[:4]}")
            raise HTTPException(409, "質問の画面が変わっていました。もう一度選んでください")
    if req.key in COPY_KEYS:
        # copy-mode（tmuxのスクロールバック閲覧）。iOSのタッチスクロールが
        # 効かない端末でもボタンでページ送りできるようにする。
        if req.key == "pgup":
            # -e: 下端までスクロールで自動的にモード解除（Escを押さなくても抜けられる）
            run([TMUX, "copy-mode", "-e", "-u", "-t", _tgt(req.session)])
        elif req.key == "pgdn":
            # copy-modeでない時は無害に失敗する（最下端まで送ると自動的に抜ける）
            run([TMUX, "send-keys", "-X", "-t", _tgt(req.session), "page-down"], quiet=True)
        elif req.key in ("wheel-up", "wheel-down") and _pane_app_scrolls(req.session):
            # 画面を自分で描くアプリ（Claude Code の全画面の表示など。alternate_on か mouse_any_flag）は、tmux に過去の行が無く
            # （history 0）、copy-mode に入ると何も動かないうえ、端末が送るホイールまで copy-mode に取られてアプリのスクロールが止まる
            # iOS アプリの端末（SwiftTerm 1.99.3）は、tmux がマウスを受けているとき
            # 指のなぞりを自分でホイールにして送り、tmux が ~/.tmux.conf の WheelUpPane の分け方でアプリに渡す。ここでも送ると 2 倍に
            # 進む（シミュレータで 1 回のなぞり: こちら 9 回・約 10 行＋端末の分 約 11 行）ので、何もしない
            pass
        elif req.key == "wheel-up":
            # スワイプスクロール用（3行ずつ）。-e: 最下端まで戻ったら自動で抜ける。素のシェルなど、tmux に過去の行があるときだけ
            run([TMUX, "copy-mode", "-e", "-t", _tgt(req.session)])
            run([TMUX, "send-keys", "-X", "-t", _tgt(req.session), "-N", "3", "scroll-up"])
        elif req.key == "wheel-down":
            run([TMUX, "send-keys", "-X", "-t", _tgt(req.session), "-N", "3", "scroll-down"], quiet=True)
        else:
            run([TMUX, "send-keys", "-X", "-t", _tgt(req.session), "cancel"], quiet=True)
    elif req.key:
        tk = _term_key(req.key)
        if tk is None:
            raise HTTPException(400, "不正なキー")
        if req.key in ("esc", "enter"):
            # 送信の確定（Enter）も残す: 文 → Enter → Esc の並びと間隔、Esc の出どころ（src）を見る（iOS 条件 387。2026-11-24・25 に、
            # 文を送って 3 秒以内に Esc が届き、送った発言が止まった）
            # 取り消し（Esc）は選択待ちの質問・作業を止めるので、いつ・どの画面のときに来たかを残す
            # （4 問の質問が取り消されたが、送ったキーの記録が無く、カードの
            # 「キャンセル」か入力欄の横の「中断」かを切り分けられなかった）
            _key_debug(req.session, req.key, req.src)
        run([TMUX, "send-keys", "-t", _tgt(req.session), tk])
    elif req.text:
        if len(req.text) > 4000:
            raise HTTPException(400, "テキストが長すぎます")
        # 改行とタブ以外の制御文字（\r \x03 等）は text 経路では送らない（キーは key 経路）
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", req.text)
        if len(text) > 2:   # 1〜2 文字の送信（iOS アプリのキーボードからの打鍵など）は計測ログに残さない（毎回ペインを読むので重い）
            _send_debug(req.session, text)
        if "\n" in text:
            # 複数行はbracketed pasteで貼り付ける（send-keys -lだと改行ごとに送信扱いになる）
            subprocess.run([TMUX, "load-buffer", "-b", "remotecode", "-"],
                           input=text.encode(), timeout=15)
            run([TMUX, "paste-buffer", "-p", "-d", "-b", "remotecode", "-t", _tgt(req.session)])
        else:
            run([TMUX, "send-keys", "-t", _tgt(req.session), "-l", "--", text])  # -- が無いと -R 等で始まる文が端末リセットになる
    else:
        raise HTTPException(400, "keyかtextを指定してください")
    return {"ok": True, "ts": time.time()}


class TermPermission(BaseModel):
    session: str
    sig: str
    allow: bool


@app.post("/api/term/permission")
def term_permission(req: TermPermission):
    """通知とアプリの中の知らせの「許可」「拒否」（iOS 合格条件 344）。画面にいま出ている許可の確かめの箱が、通知で見せた箱（sig）と
    同じときだけ、許可は 1（押すとすぐ決まる）、拒否は Esc を送る。箱が閉じていれば 409「許可の確かめはもう閉じています」、
    別の箱に替わっていれば 409「別の確かめに替わっています」（見ていないコマンドを許可しない）"""
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    perm = _perm_prompt(run([TMUX, "capture-pane", "-p", "-t", _tgt(req.session)], quiet=True))
    if not perm:
        _key_debug(req.session, "perm-refused:closed")
        raise HTTPException(409, "許可の確認はもう閉じています")
    if perm["sig"] != req.sig:
        _key_debug(req.session, "perm-refused:changed")
        raise HTTPException(409, "別の確認に替わっています")
    _key_debug(req.session, "perm-allow" if req.allow else "perm-deny")
    run([TMUX, "send-keys", "-t", _tgt(req.session), "1" if req.allow else "Escape"])
    return {"ok": True}


class TermReply(BaseModel):
    session: str
    text: str


@app.post("/api/term/reply")
def term_reply(req: TermReply):
    """通知の「返信」（iOS 合格条件 345）。その会話で Claude が動いていて、入力欄が出ているときだけ、文を入れて Enter を送る。
    Claude が終わってシェルに戻っていたら（341）、確かめ・質問・ダイアログが出ていたら、送らずに 409 を返す（シェルや選択肢に文が届かないように）"""
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", req.text).strip()
    if not text:
        raise HTTPException(400, "文がありません")
    if len(text) > 4000:
        raise HTTPException(400, "テキストが長すぎます")
    info = next((x for x in _term_claude_sessions() if x["name"] == req.session), None)
    if not info:
        raise HTTPException(409, "この会話で Claude は起動していません")
    if info.get("dialog") or info.get("status") == "choice":
        raise HTTPException(409, "確認か質問が出ています")
    if not _pane_has_input(run([TMUX, "capture-pane", "-p", "-t", _tgt(req.session)], quiet=True)):
        raise HTTPException(409, "入力欄が出ていません")
    _send_debug(req.session, text)
    if "\n" in text:
        subprocess.run([TMUX, "load-buffer", "-b", "remotecode", "-"], input=text.encode(), timeout=15)
        run([TMUX, "paste-buffer", "-p", "-d", "-b", "remotecode", "-t", _tgt(req.session)])
        time.sleep(0.5)   # 貼り付けの処理を待ってから確定する（アプリの sendMessage と同じ）
    else:
        run([TMUX, "send-keys", "-t", _tgt(req.session), "-l", "--", text])
    run([TMUX, "send-keys", "-t", _tgt(req.session), "Enter"])
    return {"ok": True}


@app.get("/api/term/copy")
def term_copy(session: str, lines: int = 2000):
    # 画面+スクロールバックのテキストを返す（クライアントがクリップボードへコピー）。
    # -J: 折り返された行を連結して元の1行に戻す
    if not SESSION_RE.match(session):
        raise HTTPException(400, "不正なセッション名")
    text = run([TMUX, "capture-pane", "-p", "-J", "-t", _tgt(session),
                "-S", f"-{min(lines, 10000)}"])
    return {"text": text}


# セッションの見せ名（日本語の概要）。tmuxセッション名は固定で、表示用の概要だけを持つ
TITLES_FILE = BASE / "term-titles.json"


def _load_titles() -> dict:
    try:
        return json.loads(TITLES_FILE.read_text())
    except Exception:
        return {}


class TermTitle(BaseModel):
    session: str
    title: str


@app.post("/api/term/title")
@_serialized
def term_title(req: TermTitle):
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    title = req.title.strip()[:40]
    if not title:
        raise HTTPException(400, "概要が空です")
    titles = _load_titles()
    titles[req.session] = title
    _write_json(TITLES_FILE, titles)
    return {"ok": True}


class TermKill(BaseModel):
    session: str


@app.post("/api/term/kill")
@_serialized
def term_kill(req: TermKill):
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    run([TMUX, "kill-session", "-t", _tgt(req.session)])
    _forget_banner(req.session)
    titles = _load_titles()
    if req.session in titles:  # 見せ名も片付ける
        titles.pop(req.session)
        _write_json(TITLES_FILE, titles)
    return {"ok": True}


# ---------- Mac tmuxセッションのClaude会話ビュー ----------
# Macのtmux内で対話起動しているClaude Codeを、チャット形式で確認・操作する。
# 表示 = ~/.claude/projects/ のセッションJSONLをパース、入力 = tmux send-keys。
# どちらもMacの画面と同じ実体を見る/触るので完全に同期する。

CLAUDE_PROJECTS = HOME / ".claude" / "projects"
TERM_RUNNING_SECS = 20  # JSONLがこの秒数以内に更新されていれば「作業中」


RESUME_RE = re.compile(r"--resume[= ]+([0-9a-f-]{36})")


_PROC_TABLE: dict = {"at": 0.0, "children": {}}
_PROC_TABLE_LOCK = threading.Lock()
PROC_TABLE_TTL = 1.0


def _proc_children() -> dict[str, list[tuple[str, str]]]:
    """親の pid → [(子の pid, コマンド)]。ps を 1 回だけ流して作り、PROC_TABLE_TTL 秒使い回す。
    前は会話ごとに pgrep と ps を 2〜3 回起動していて、会話が 20 あると一覧 1 回で約 50 回になり、
    Mac の負荷が高いときに一覧と会話の口が 1.5〜3 秒かかった（2026-12-05 iOS の撮影チェックの会話の撮影が「読み込み中」のまま外れた）"""
    with _PROC_TABLE_LOCK:
        now = time.monotonic()
        if now - _PROC_TABLE["at"] < PROC_TABLE_TTL:
            return _PROC_TABLE["children"]
        children: dict[str, list[tuple[str, str]]] = {}
        for line in run(["/bin/ps", "-axo", "pid=,ppid=,command="], quiet=True).splitlines():
            m = re.match(r"\s*(\d+)\s+(\d+)\s+(.*)", line)
            if m:
                children.setdefault(m.group(2), []).append((m.group(1), m.group(3)))
        _PROC_TABLE.update(at=now, children=children)
        return children


def _pane_claude_pid(pane_pid: str) -> str | None:
    # ペインのシェル直下のclaudeプロセスPID
    for pid, command in _proc_children().get(str(pane_pid), []):
        if re.search(r"(^|/)claude( |$)", command):
            return pid
    return None


def _claude_proc_starts() -> dict[str, float]:
    # 全claude CLIプロセスの起動時刻（epoch）
    starts = {}
    for line in run(["/bin/ps", "-axo", "pid=,lstart=,command="]).splitlines():
        m = re.match(r"\s*(\d+)\s+(\w+ \w+ +\d+ [\d:]+ \d{4})\s+(.*)", line)
        if not m or not re.search(r"(^|/)claude( |$)", m.group(3)):
            continue
        try:
            starts[m.group(1)] = datetime.datetime.strptime(
                re.sub(r" +", " ", m.group(2)), "%a %b %d %H:%M:%S %Y").timestamp()
        except ValueError:
            continue
    return starts


# 起動時刻の近さによる帰属は、同じフォルダで会話が並行すると取り違える。
# 終了済みプロセスのJSONLは「その直前に起動して今も生きているclaude」に流れ込み、
# 新しいぶん最新mtimeを奪って、そのペイン本来の会話を隠す（逆に本来の会話を
# 他ペインに取られた側は候補ゼロ＝「起動中」のまま出てこない）。
# 候補が絞れないときは、ペインに実際に映っている本文と突き合わせて決める。
_pane_pick_cache: dict[str, tuple] = {}  # session -> (候補キー, 選んだPath, 判定時刻)
PANE_PICK_TTL = 30       # 候補が変わらなくてもこの秒数で見直す
PANE_PICK_LINES = 400    # 突き合わせに使うペインの行数
PANE_PICK_MAX = 8        # 突き合わせる候補の上限（新しい順）


def _norm_for_pane(s: str) -> str:
    """ペイン表示とJSONL本文を突き合わせるための正規化。
    ペインは折り返し・字下げが入り、太字などの記号は描画時に消えるので落とす"""
    return re.sub(r"[\s*`#>_|~-]+", "", s)


def _jsonl_tail_texts(fp: Path, limit: int = 6, max_bytes: int = 120_000) -> list[str]:
    """末尾の発言本文（ユーザー・Claude）を新しい順に返す"""
    try:
        size = fp.stat().st_size
        with open(fp, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    out = []
    for line in reversed(data.splitlines()):
        if len(out) >= limit:
            break
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("type") not in ("user", "assistant"):
            continue
        if o.get("isSidechain") or o.get("isMeta"):
            continue
        content = (o.get("message") or {}).get("content")
        if isinstance(content, list):
            content = " ".join(b.get("text", "") for b in content
                               if isinstance(b, dict) and b.get("type") == "text")
        if isinstance(content, str) and content.strip():
            out.append(content.strip())
    if max_bytes < 1_000_000 and not any(len(_norm_for_pane(t)) >= 16 for t in out):
        return _jsonl_tail_texts(fp, limit=limit, max_bytes=1_000_000)
    return out


def _match_by_pane(session: str, cands: list[Path]) -> Path | None:
    """ペインに映っている会話と本文が一致するJSONLを選ぶ。
    一致が無ければNone（呼び出し側の従来の決め方に任せる）"""
    pane = _norm_for_pane(run([TMUX, "capture-pane", "-p", "-J",
                               "-S", f"-{PANE_PICK_LINES}", "-t", _tgt(session)]))
    if len(pane) < 40:  # 起動直後などで画面がほぼ空
        return None
    best, best_score = None, 0
    for f in cands:
        frags = [_norm_for_pane(t)[:40] for t in _jsonl_tail_texts(f)]
        # 「ok」等の短い相槌はどの会話にも出るので判定に使わない
        score = sum(1 for fr in frags if len(fr) >= 16 and fr in pane)
        if score > best_score:
            best, best_score = f, score
    return best


def _pane_pick(session: str, claude_pid: str, cands: list[Path]) -> Path | None:
    # 1Hzのポーリングで毎回突き合わせないよう、候補の顔ぶれが変わるまで使い回す
    key = (claude_pid, tuple(sorted(f.name for f in cands)))
    now = datetime.datetime.now().timestamp()
    prev = _pane_pick_cache.get(session)
    if prev and prev[0] == key and now - prev[2] < PANE_PICK_TTL:
        return prev[1]
    picked = _match_by_pane(session, cands)
    _pane_pick_cache[session] = (key, picked, now)
    return picked


CLAUDE_SESSIONS = HOME / ".claude" / "sessions"
CLAUDE_JOBS = HOME / ".claude" / "jobs"
_UNKNOWN = object()


_PANE_JOB_LINE_RE = re.compile(r"^─{3,} (.+?) ─+\s*$")


def _pane_open_job(session: str):
    """対話の画面が裏の作業（bg の job）を開いているとき、入力欄の上の線（「─── <名前> ─」）から
    その job の (sessionId, cwd, jobId) を返す。名前で照らすのは kind bg の申告ファイルの name・formerNames と、
    止まった job の ~/.claude/jobs/*/state.json の name。読めない・合わないなら None。
    jobId（3 つ目）は会話の画面に job の状態を出すのに使う（合格条件 324）。申告ファイルに jobId が無ければ None"""
    if not session:
        return None
    names = [m.group(1).strip() for ln in run([TMUX, "capture-pane", "-p", "-t", _tgt(session)], quiet=True).splitlines()
             if (m := _PANE_JOB_LINE_RE.match(ln.rstrip()))]
    if not names:
        return None
    want = names[-1]
    # 狭い画面では名前の末尾が「…」で切れるので、前の部分で照らす
    cut = want.endswith("…")
    want = want.rstrip("…").strip()
    if not want:
        return None

    def hit(n):
        return isinstance(n, str) and (n.startswith(want) if cut else n == want)

    for f in CLAUDE_SESSIONS.glob("*.json"):
        try:
            b = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(b, dict) or b.get("kind") != "bg" or not isinstance(b.get("sessionId"), str):
            continue
        former = [x.get("name") for x in (b.get("formerNames") or []) if isinstance(x, dict)]
        if hit(b.get("name")) or any(hit(n) for n in former):
            jid = b.get("jobId")
            return b["sessionId"], b.get("cwd"), jid if isinstance(jid, str) and jid else None
    for f in CLAUDE_JOBS.glob("*/state.json"):
        try:
            b = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(b, dict) and hit(b.get("name")) and isinstance(b.get("sessionId"), str):
            return b["sessionId"], b.get("cwd"), f.parent.name
    return None


# 会話を裏の作業（bg の job）に移した tmux のセッション → 会話のログに出している job（合格条件 324）。
# _session_file_jsonl が移した先をたどるたびに書き、_parked_job_info が claude-log に job の状態として返す
_parked_jobs: dict[str, dict] = {}
_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _job_process(job: str):
    """job のプロセスの申告（~/.claude/sessions/<pid>.json の kind bg・jobId）と、そのプロセスが生きているか。
    待機用の予備（spare）は数えない。申告が無ければ (None, False)"""
    for f in CLAUDE_SESSIONS.glob("*.json"):
        try:
            b = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(b, dict) or b.get("kind") != "bg" or b.get("jobId") != job or b.get("spare"):
            continue
        try:
            os.kill(int(b.get("pid") or f.stem), 0)
            return b, True
        except ProcessLookupError:
            return b, False
        except (OSError, ValueError, TypeError):
            return b, True     # 権限などで確かめられないときは生きているとみなす（申告ファイルはプロセスが消えると消える）
    return None, False


def _parked_job_info(session: str):
    """会話を裏の作業に移したときの、その作業の状態（合格条件 324）。移していなければ None。
    state は Claude Code の job の状態（~/.claude/jobs/<id>/state.json の state: starting・working・blocked・done・failed・stopped。
    `claude agents --json` と同じ名前）をアプリ向けにまとめたもの:
      running（動いている。working・starting。working でもプロセスが無ければ stopped）・waiting（返事待ち。blocked）・
      done（終わった）・stopped（止まった）・failed（エラーで止まった）・unknown（読めない）。
    open は Mac の画面がその job を開いている（入力欄の上に「─── <名前> ─」の線）か"""
    p = _parked_jobs.get(session)
    if not p:
        return None
    job = p["job"]
    out = {"id": job, "name": None, "state": "unknown", "raw": None, "detail": None,
           "since": None, "updated": None, "open": bool(p.get("open")), "alive": False}
    st = None
    if _JOB_ID_RE.fullmatch(job):
        try:
            st = json.loads((CLAUDE_JOBS / job / "state.json").read_text())
        except (OSError, ValueError):
            st = None
    proc, alive = _job_process(job)
    out["alive"] = alive
    raw = None
    if isinstance(st, dict):
        raw = st.get("state") if isinstance(st.get("state"), str) else None
        for k, src in (("name", "name"), ("since", "createdAt"), ("updated", "updatedAt")):
            if isinstance(st.get(src), str) and st[src]:
                out[k] = st[src]
        d = st.get("detail")
        if isinstance(d, str) and d.strip():
            out["detail"] = d.strip()[:400]
    if not out["name"] and proc and isinstance(proc.get("name"), str):
        out["name"] = proc["name"]
    out["raw"] = raw
    if raw == "starting" or (raw == "working" and alive):
        out["state"] = "running"
    elif raw == "working":
        out["state"] = "stopped"     # 動いている申告のままプロセスが消えた（外から止められた等）
    elif raw == "blocked":
        out["state"] = "waiting"
    elif raw in ("done", "failed", "stopped"):
        out["state"] = raw
    elif raw is None and alive and proc and proc.get("status") == "busy":
        out["state"] = "running"     # state.json が読めないが、プロセスは作業中と申告している
    return out


def _parked_probe(session: str):
    """claude-log のロングポーリングの見張りに足す、job の状態のファイルの更新時刻（合格条件 324。実行中 → 完了 を早く出す）"""
    p = _parked_jobs.get(session)
    if not p or not _JOB_ID_RE.fullmatch(p["job"]):
        return None
    try:
        return p["job"], (CLAUDE_JOBS / p["job"] / "state.json").stat().st_mtime_ns
    except OSError:
        return p["job"], None


def _session_file_jsonl(pdir: Path, claude_pid: str, session: str = ""):
    """Claude Code自身が書く ~/.claude/sessions/<pid>.json のsessionIdからJSONLを引く。
    プロセスと会話の対応が本体の申告で決まるので、推定（起動時刻・画面突き合わせ）
    より先に使う。ファイルが無い・読めない・別フォルダのものなら_UNKNOWN（推定へ）。
    対応は分かったがJSONL未作成（最初のメッセージ前）ならNone"""
    try:
        o = json.loads((CLAUDE_SESSIONS / f"{claude_pid}.json").read_text())
        sid, cwd = o["sessionId"], o["cwd"]
    except (OSError, ValueError, KeyError, TypeError):
        if session:
            _parked_jobs.pop(session, None)
        return _UNKNOWN
    # 対話のプロセスが会話を裏の作業（kind: bg の job）へ移すと、対話側の記録には
    # parkedJobId が付き、会話の続きは job 側の sessionId の JSONL に書かれる。
    # 移した先をたどらないと、古い JSONL を読み続けて新しい返答が出ない
    job = o.get("parkedJobId")
    shown, opened = None, None   # 会話のログに出す job と、画面が開いている job（合格条件 324 の状態の表示に使う）
    if isinstance(job, str) and job:
        found = False
        shown = job
        # 移した後、画面では別の job を開き直せる（job 一覧から選ぶ・止まった後に打った発言が新しい job になる）。
        # parkedJobId は移した時点のまま変わらないので、画面がいま開いている job を先に見る
        # （home-3 は 2b9ceb4a を開いていたのに 866f5bdb を返した）
        opened = _pane_open_job(session)
        if opened and SESSION_ID_RE.match(opened[0]):
            sid, cwd = opened[0], opened[1] or cwd
            found = True
            if opened[2]:
                shown = opened[2]
        for f in ([] if found else CLAUDE_SESSIONS.glob("*.json")):
            try:
                b = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(b, dict) and b.get("jobId") == job and b.get("kind") == "bg" \
                    and isinstance(b.get("sessionId"), str) and SESSION_ID_RE.match(b["sessionId"]):
                sid, cwd = b["sessionId"], b.get("cwd", cwd)
                found = True
                break
        # job のプロセスが止まると sessions/ の申告ファイルは消えるが、~/.claude/jobs/<job>/state.json は残る。
        # ここに落とさないと、対話側の古い sessionId（移す前の記録）に戻り、会話が移した時点まで巻き戻って見える
        # （job 866f5bdb が 07:52 に止まり、home-3 が前日 18:55 の記録を出した）
        if not found and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job):
            try:
                b = json.loads((CLAUDE_JOBS / job / "state.json").read_text())
            except (OSError, ValueError):
                b = None
            if isinstance(b, dict) and isinstance(b.get("sessionId"), str) and SESSION_ID_RE.match(b["sessionId"]):
                sid, cwd = b["sessionId"], b.get("cwd", cwd)
    if session:
        # 会話を裏の作業に移したことと、その作業の状態を会話の画面に出す（合格条件 324。claude-log の job）
        if shown:
            _parked_jobs[session] = {"job": shown, "parked": job, "open": bool(opened and opened[2] == shown)}
        else:
            _parked_jobs.pop(session, None)
    if not isinstance(sid, str) or not SESSION_ID_RE.match(sid) \
            or not isinstance(cwd, str) \
            or re.sub(r"[^A-Za-z0-9]", "-", cwd) != pdir.name:
        return _UNKNOWN
    fp = pdir / f"{sid}.jsonl"
    return fp if fp.exists() else None


def _match_jsonl(pdir: Path, claude_pid: str, session: str = "") -> Path | None:
    # ペインのclaudeプロセスに対応するセッションJSONLを特定する。
    # 同じプロジェクトdirには他のclaude（tmux外の対話等）のJSONLが混在するため
    # 「最新mtime」では誤対応する。手順: Claude Codeのセッションファイルがあれば
    # そのIDで確定。なければ --resume引数のID。
    # それも無ければ各JSONLを「作成時刻の直前に起動したclaudeプロセス」に帰属させ、
    # 候補が2本以上に割れたら（＝この方式では決まらない）ペインの画面で確定する。
    known = _session_file_jsonl(pdir, claude_pid, session)
    if known is not _UNKNOWN:
        return known
    cmd = run(["/bin/ps", "-o", "command=", "-p", claude_pid])
    m = RESUME_RE.search(cmd)
    if m:
        fp = pdir / f"{m.group(1)}.jsonl"
        return fp if fp.exists() else None
    starts = _claude_proc_starts()
    proc_start = starts.get(claude_pid, 0)
    mine, unclaimed, live = [], [], []
    for f in pdir.glob("*.jsonl"):
        # チームサブエージェント（Agentツールで召喚した相手）のJSONLは除く。
        # サブエージェントはOSプロセスを持たないため、この帰属ロジックでは
        # 「親のclaudeプロセスの子」として親に帰属してしまい、しかも活発に
        # 書き込まれるので最新mtimeを奪って親の会話を隠してしまう
        if _probe_subagent(f):
            continue
        st = f.stat()
        # このclaudeが動き出した後にも書かれている＝このペインの会話でありうる。
        # 起動時刻の帰属で他ペインに取られたものも、突き合わせ用にここへ残す
        if st.st_mtime >= proc_start:
            live.append(f)
        birth = st.st_birthtime
        owners = {pid: birth - t for pid, t in starts.items() if t <= birth + 5}
        if not owners:
            unclaimed.append(f)  # 稼働中の全プロセスより古い＝resume/continueされた過去セッション
        elif min(owners, key=owners.get) == claude_pid:
            mine.append(f)
    # --continue/-c 起動は既存セッションを引き継ぐため、未帰属の最新を充てる
    pool = mine or (unclaimed if ("--continue" in cmd or " -c" in f" {cmd}") else [])
    if session:
        cands = sorted({f: None for f in pool + live},
                       key=lambda f: f.stat().st_mtime, reverse=True)[:PANE_PICK_MAX]
        if cands:
            hit = _pane_pick(session, claude_pid, cands)
            if hit:
                return hit
    return max(pool, key=lambda f: f.stat().st_mtime) if pool else None


def _jsonl_title(fp: Path, max_bytes: int = 200_000) -> str:
    return _jsonl_title_info(fp, max_bytes)[0]


def _jsonl_title_info(fp: Path, max_bytes: int = 200_000) -> tuple[str, bool]:
    """(タイトル, AIタイトルが付いているか)。

    Claude Codeが自動生成する会話タイトル（ai-title行）を拾う。無ければ最初の
    ユーザー発話。AIタイトルは何度かやりとりして初めて付くので、付いていない
    ものは「ok」と答えただけで終わった使い捨てのことが多い（一覧の並びに使う）"""
    size = fp.stat().st_size
    with open(fp, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            f.readline()
        data = f.read().decode("utf-8", "replace")
    title, first_user = "", ""
    for line in data.splitlines():
        if '"ai-title"' not in line and (first_user or '"type":"user"' not in line):
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("type") == "ai-title" and o.get("aiTitle"):
            title = o["aiTitle"]
        elif not first_user and o.get("type") == "user" and not o.get("isMeta"):
            c = (o.get("message") or {}).get("content")
            c = _unwrap_pasted(c) if isinstance(c, str) else ""
            if c and not c.startswith("<"):
                first_user = c.replace("\n", " ")
    return title or first_user[:30] or "無題", bool(title)



def _term_claude_sessions() -> list[dict]:
    custom_titles = _load_titles()  # ユーザーが付けた概要が最優先
    sessions = []
    for line in run([TMUX, "list-panes", "-a", "-F",
                     "#{session_name}\t#{pane_pid}\t#{pane_current_path}"]).splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        name, pane_pid, path = parts
        if name == MODELS_SCAN_SESSION:  # モデル検出用の内部セッションは見せない
            continue
        if _session_hidden(name):  # 設定で隠したセッション（通知も出さない）
            continue
        claude_pid = _pane_claude_pid(pane_pid)
        if not claude_pid:
            codex = codex_sessions.session(name, pane_pid, path, run, TMUX, HOME, custom_titles) if codex_sessions else None
            if codex:
                sessions.append(codex)
            continue
        pdir = CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", path)
        # プロジェクトdir自体も最初のメッセージまで作られない（新規フォルダの初回起動）
        jsonl = _match_jsonl(pdir, claude_pid, name) if pdir.is_dir() else None
        if jsonl is None:
            # claudeは起動しているがJSONL未作成（最初のメッセージ前・信頼確認中）。
            # 「起動中」として一覧に出し、チャットビューを開けるようにする。
            # 起動直後はセットアップ系ダイアログ（信頼確認・auto mode等）が出て
            # 止まりやすいので、ここでも画面の選択待ちを検知する
            spinner, choice, dialog, _lim, login = _pane_state(name)
            sessions.append({
                "name": name, "title": custom_titles.get(name, "新規会話"),
                "path": path.replace(str(HOME), "~"),
                "jsonl": None,
                "status": "choice" if (choice or dialog) else "starting",
                "dialog": dialog or None, "limit": None, "login": login,
                "updated": datetime.datetime.now().isoformat(timespec="seconds"),
            })
            continue
        mtime = jsonl.stat().st_mtime
        # 実行中判定はtmux画面のClaude Code自身の表示（スピナー行）で行う。
        # 旧方式（JSONLのmtime鮮度）は停止後も最大20秒「作業中」に見え、
        # 逆に長いツール実行中はログが書かれずidleに見える両方向の誤りがあった
        spinner, choice, dialog, limit, login = _pane_state(name, claude_pid)
        # 上限到達は作業が止まっている状態。ただし選択UIが開いていれば、そちらの
        # 方が先に手を打てる（/usage-credits のダイアログ等）ので選択待ちを優先する
        limited = bool(limit and limit["kind"] == "hit")
        if spinner:
            _running_since.setdefault(name, time.time())
        else:
            _running_since.pop(name, None)
        status = "running" if spinner else ("choice" if choice or dialog else "limited" if limited else "idle")
        # 入力待ちでも裏で作業が動いていれば数を付ける（status は変えない。通知・PWA は今のまま。iOS の一覧は「バックグラウンド」の札。350）
        if status == "idle":
            got = _last_capture.get(name)   # すぐ前に _pane_state が取り込んだ画面を使う（取り込みを 1 回減らす）
            bg = _pane_background(got[1] if got and time.monotonic() - got[0] < 1.0
                                  else run([TMUX, "capture-pane", "-p", "-t", _tgt(name)], quiet=True))
        else:
            bg = None
        sessions.append({
            "name": name,
            "title": custom_titles.get(name) or _jsonl_title(jsonl),
            "path": path.replace(str(HOME), "~"),
            "jsonl": str(jsonl),
            "status": status,
            "background": bg if bg and any(bg.values()) else None,
            "spinner": spinner,
            "dialog": dialog or None,
            "limit": limit,
            "login": login,
            "updated": datetime.datetime.fromtimestamp(mtime).isoformat(timespec="seconds"),
        })
    for item in sessions:
        item.setdefault("provider", "claude")
    return sessions


# Claude Code実行中のスピナー行。例: 「✽ Razzle-dazzling… (7m 12s · ↓ 27.1k tokens)」
# 旧バージョンは「(esc to interrupt)」を表示していたため両方を見る。
# 注意: 完了後は「✻ Worked for 41s」形式の集計行がずっと残る（v2.1.230実測）。
# 「for 41s」を実行中の印に使うと完了後も永遠にrunningになるので、
# 実行中にしか出ない「…に続く括弧」を必須にしている
BUSY_SPINNER_RE = re.compile(r"^[✢✳✶✻✽✺∗*·]\s?\S.*…\s*\(", re.M)

# 長文応答のストリーミング中はスピナーが一切表示されない（本文が伸びていくだけ。
# v2.1.230実測: 生成開始0.4秒でスピナーが消え、以降完了まで画面上は待機と同じ形）。
# そのため「入力箱より上の画面内容が動いているか」で実行中を補完する。
# 下端6行（入力箱・ステータスバー。時計・使用量など待機中も変わる表示はここ）は
# ハッシュから除外する
_pane_change: dict = {}  # session名 -> [本文ハッシュ, 最後に変化を観測した時刻]
PANE_CHANGE_HOLD = 8     # 秒。最後の変化からこの間はrunning扱い（サンプリング間隔より長く）


# 再開直後に数秒おきで入れ替わるtmuxの案内行（"tmux detected · scroll with
# PgUp/PgDn"、"tmux focus-events off"）。これを画面の変化と数えると、何もして
# いないのに30秒近く「作業中」になる（v2.1.258実測）
TMUX_HINT_RE = re.compile(r"^\s*tmux (detected|focus-events)\b")


def _pane_body_running(name: str, pane: str) -> bool:
    import hashlib
    import time
    body = "\n".join(l for l in pane.rstrip().splitlines()[:-6]
                     if not TMUX_HINT_RE.match(l))
    h = hashlib.md5(body.encode()).hexdigest()
    ent = _pane_change.get(name)
    now = time.time()
    if ent is None:
        # 初回観測（サーバー起動直後など）は「動いた」と数えない
        _pane_change[name] = [h, 0.0]
        return False
    if ent[0] != h:
        ent[0], ent[1] = h, now
        return True
    return now - ent[1] < PANE_CHANGE_HOLD


# Claude Code が自分で出す会話の状態（busy・waiting・idle）。`claude agents --json` が、動いている会話の pid と status を出す
# （2.1.333。2.1.332 の会話も出る。2026-12-01 に確かめた）。busy は返答の途中でスピナーが消えている間も続くので、
# 本文の変化からの推し量り（_pane_body_running）より先に使う。ただし busy は、返答を終えて入力欄で待っている間も、バックグラウンドの
# シェル・モニター・エージェントが動いていれば出る（の会話が
# 28 分「応答を出力中…」のままだった）。画面の足の行にそれらの数があるときは推し量りに戻し、入力待ち＋バックグラウンド（iOS 条件 350）にする。一覧は数秒ごとに全部の会話を見るので、1 回の結果を AGENTS_TTL 秒使い回し、
# 失敗したら AGENTS_RETRY 秒は呼ばずに推し量りに戻す
AGENTS_TTL = 2.0
AGENTS_RETRY = 60
_agents_cache: dict = {"at": 0.0, "map": None}
_agents_lock = threading.Lock()


AGENTS_MAX_AGE = 10.0   # これより古い結果は使わず推し量りに戻す（取り直しが続けて失敗・遅いとき）


def _agents_refresh() -> None:
    """claude agents --json を呼んで結果を書き替える。鍵は書き替えるときだけ持つ（CLI の起動は 0.2〜1 秒かかるので、待たせない）"""
    m = None
    try:
        r = subprocess.run([CLAUDE_BIN, "agents", "--json"], capture_output=True, text=True, timeout=5,
                           cwd=str(HOME), stdin=subprocess.DEVNULL)
        rows = json.loads(r.stdout) if r.returncode == 0 else None
        if isinstance(rows, list):
            m = {str(x["pid"]): x.get("status") for x in rows if isinstance(x, dict) and x.get("pid")}
        else:
            print(f"[agents] 終了コード {r.returncode}: {(r.stderr or r.stdout)[:200]}")
    except Exception as e:
        print(f"[agents] {e!r}")
    with _agents_lock:
        _agents_cache.update(at=time.monotonic(), map=m, busy=False)


def _claude_agent_status(pid: str | None) -> str | None:
    """会話（claude の pid）の status。分からなければ None。
    古くなったら裏のスレッドで取り直し、その間は前の結果を返す（要求は CLI の完了を待たない。最初の 1 回だけ待つ）"""
    if not pid:
        return None
    with _agents_lock:
        now = time.monotonic()
        c = _agents_cache
        stale = not c["at"] or now - c["at"] >= (AGENTS_TTL if c["map"] is not None else AGENTS_RETRY)
        start = stale and not c.get("busy")
        if start:
            c["busy"] = True
        first = not c["at"]
    if start and first:
        _agents_refresh()
    elif start:
        threading.Thread(target=_agents_refresh, daemon=True, name="agents-refresh").start()
    with _agents_lock:
        m, at = _agents_cache["map"], _agents_cache["at"]
    if m is None or time.monotonic() - at > AGENTS_MAX_AGE:
        return None
    return m.get(str(pid))


_last_capture: dict[str, tuple[float, str]] = {}   # 会話の名前 → (取り込んだ時刻, 画面)。一覧で同じ画面を 2 回取り込まないため


def _pane_state(name: str, claude_pid: str | None = None) -> tuple[str, bool, str, dict | None, dict | None]:
    """(スピナー行, 選択UI待ちか, 番号なしダイアログの画面テキスト, 上限の状態,
    ログイン画面の状態) を返す。スピナーは停止中なら空文字。
    選択UI（AskUserQuestion・permission確認等の「❯ 1.」）が開いている間は
    JSONLが更新されず送信テキストもダイアログに食われるため、状態として返して
    フロントで「選択待ち」を明示できるようにする。
    利用上限（5時間・週次・spend limit等）はJSONLに残らないまま画面だけに出て
    作業が止まるので、同じくペインから読んで状態にする"""
    pane = run([TMUX, "capture-pane", "-p", "-t", _tgt(name)])
    _last_capture[name] = (time.monotonic(), pane)
    lines = pane.splitlines()[-25:]
    spinner = ""
    for line in reversed(lines):
        if BUSY_SPINNER_RE.match(line):
            spinner = re.sub(r"\s*\(esc to interrupt\)\s*", "", line).strip()
            break
    if not spinner and "esc to interrupt" in "\n".join(lines).lower():
        spinner = "実行中…"
    m = TERM_PROMPT_RE.search(pane)
    choice = bool(m and TERM_PROMPT_OPT2_RE.search(pane[m.end():m.end() + 600]))
    # 番号なしダイアログ（auto modeセットアップ・保存確認等）。スピナー表示中・
    # 番号付き選択中は探さない（ダイアログと共存しないし、誤検知の余地だけ増える）。
    # 本文変化のrunningフォールバックより先に判定する: ダイアログ表示中の画面変化は
    # カーソル移動（キー操作）であってストリーミングではない。ここでrunning扱いに
    # すると、キーを押すたびに選択待ちカードが数秒消える（実測）
    dialog = "" if (spinner or choice) else _pane_dialog(pane)
    login = _pane_login(pane, name)
    in_login = bool(login and login["stage"] != "needed")
    if in_login:
        # /loginの画面はJSONLに一切書かれないTUI。方式選択（❯ 1.）は番号付き
        # 選択に見え、コード入力画面は入力欄が「>」で❯が無いため何にも見えない。
        # どちらも専用カードで扱うので、汎用の選択待ち検知からは外す。
        # 画面が切り替わった直後の本文変化をrunning扱いにもしない
        choice, dialog = True, ""
    if not spinner and not choice and not dialog:
        guess = _pane_body_running(name, pane)   # 推し量りは毎回呼び、画面の控えを新しく保つ
        status = _claude_agent_status(claude_pid)
        if status is not None and not any(_pane_background(pane).values()):
            guess = status == "busy"
        if guess:
            spinner = "応答を出力中…"
    return spinner, choice, dialog, usage_limit.detect(pane), login


# バックグラウンドの作業（iOS 合格条件 350）。返事を終えて入力欄が出ていても、裏でシェル・モニター・エージェントが動いていれば作業は
# 終わっていない。Claude Code は入力欄の下の
# 足の行に数を出す（2026-11-15 の send-debug.log の実物: 「⏵⏵ auto mode on · 1 shell」「· 2 shells」「· 1 shell, 1 monitor」「· ← 2 agents」）。
# 動いているエージェントは「◯ general-purpose  … 7m 13s · ↓ 219.4k tokens」の行（「← for agents」は案内で数ではない）
BG_COUNT_RE = re.compile(r"(?:·|,)\s*(?:←\s*)?(\d+)\s+(shells?|monitors?|agents?)\b")
BG_AGENT_ROW_RE = re.compile(r"^\s*◯\s+\S.*·\s*[↓↑]\s*[\d.]+k?\s+tokens")
# 種類が混ざると「· 2 background tasks」とまとめて出る（2.1.336。シェルとエージェントが 1 つずつのとき。2026-12-04 に確認）。
# 窓が狭いと「2 background tas」で切れるので、頭だけで見る。種類は分からないので tasks に数える
BG_TASKS_RE = re.compile(r"(?:·|,)\s*(\d+)\s+background\s+t")
# ワークフロー（Workflow のツール）は、足の行の下に「◯ 名前  ▰▰▰▱▱▱」の進み具合の行を出し、入力欄の上に「✻ Waiting for 1 dynamic workflow to finish」を出す。
# どちらも数えないと、返答を終えた会話が「応答を出力中…」のままになる（2026-12-05 本人の報告。claude agents --json は busy を返す）
BG_WORKFLOW_ROW_RE = re.compile(r"^\s*◯\s+\S.*[▰▱]{3,}")
BG_WORKFLOW_WAIT_RE = re.compile(r"Waiting for (\d+) (?:dynamic )?workflows?")


def _pane_background(pane: str) -> dict:
    """画面の下の行から、バックグラウンドで実行中のシェル・モニター・エージェント・ワークフローの数を読む。
    {"shells", "monitors", "agents", "tasks", "workflows"}（無ければ 0）。tasks は種類の分からない「N background tasks」の数。
    アプリは知らない欄（tasks・workflows）を読み飛ばす"""
    tail = pane.rstrip().splitlines()[-14:]
    out = {"shells": 0, "monitors": 0, "agents": 0, "tasks": 0, "workflows": 0}
    rows = wf_rows = 0
    for ln in tail:
        if BG_AGENT_ROW_RE.match(ln):
            rows += 1
        elif BG_WORKFLOW_ROW_RE.match(ln):
            wf_rows += 1
        for n in BG_WORKFLOW_WAIT_RE.findall(ln):
            out["workflows"] = max(out["workflows"], int(n))
        for n, kind in BG_COUNT_RE.findall(ln):
            key = "shells" if kind.startswith("shell") else "monitors" if kind.startswith("monitor") else "agents"
            out[key] = max(out[key], int(n))
        for n in BG_TASKS_RE.findall(ln):
            out["tasks"] = max(out["tasks"], int(n))
    out["agents"] = max(out["agents"], rows)
    out["workflows"] = max(out["workflows"], wf_rows)
    return out


def _pane_has_input(pane: str) -> bool:
    """Claude Code の入力欄（罫線に挟まれた❯の行）が画面にあるか"""
    lines = pane.rstrip().splitlines()
    for i, line in enumerate(lines):
        if re.match(r"^\s*│?\s*❯", line) and (
                (i > 0 and TERM_RULE_RE.match(lines[i - 1])) or
                (i + 1 < len(lines) and TERM_RULE_RE.match(lines[i + 1]))):
            return True
    return False


@app.get("/api/term/claude-starting")
def term_claude_starting(session: str):
    """新規セッションの起動待ち判定（フロントのポーリング用）。
    ready: Claude の入力欄が出て、文を受け取れる。前は Claude のプロセスがあるだけで ready にしていて、
    信頼の確認画面（Quick safety check）が出ている間・描かれる前に、クライアントが送った「/model …」と
    Enter がその画面に届き、Enter が最初の選択肢「No, exit」を確定して Claude が終わった（2026-11-15）。
    dialog: 起動の確認画面（信頼の確認・auto mode の案内など）が出ていて、人が選ぶのを待っている。
    クライアントは文を送らずに会話を開き、選択待ちのカードで選ばせる"""
    if not SESSION_RE.match(session):
        raise HTTPException(400, "不正なセッション名")
    info = next((s for s in _term_claude_sessions() if s["name"] == session), None)
    # 番号つきの確認画面（❯ 1.）は dialog でなく status の choice に出る
    dialog = bool(info and (info.get("dialog") or info.get("status") == "choice"))
    ready = False
    if info is not None and not dialog:
        if info.get("provider") != "claude":
            ready = True   # Codex は前のまま（プロセスがあれば ready）
        else:
            ready = _pane_has_input(run([TMUX, "capture-pane", "-p", "-t", _tgt(session)]))
    exists = subprocess.run([TMUX, "has-session", "-t", _tgt(session)],
                            capture_output=True).returncode == 0
    return {"ready": ready, "dialog": dialog, "session_exists": exists}


# ---------- セッションのAPI換算コスト ----------
# $/1Mトークン（input, output）。cache創出は1.25倍・cache読取は0.1倍で計上
MODEL_PRICES = {"fable": (10.0, 50.0), "opus": (5.0, 25.0),
                "sonnet": (3.0, 15.0), "haiku": (1.0, 5.0)}
_cost_cache: dict = {}  # path -> [offset, cost_usd]（増分読みで全期間を積算）


def _session_cost(fp: Path) -> float:
    """JSONL全体のusageからAPI換算コスト($)を増分集計する"""
    key = str(fp)
    offset, cost = _cost_cache.get(key, [0, 0.0])
    size = fp.stat().st_size
    if size < offset:  # ファイルが作り直された
        offset, cost = 0, 0.0
    if size > offset:
        with open(fp, "rb") as f:
            f.seek(offset)
            while True:
                line = f.readline()
                if not line:
                    break
                try:
                    o = json.loads(line)
                except Exception:
                    if not line.endswith(b"\n"):
                        break  # 書き込み途中の行。次回この位置から読み直す
                    offset = f.tell()
                    continue
                offset = f.tell()  # offset は常に読み切った行の直後（旧実装は行の先頭から
                # 読み直す際に1行捨てていて、1行ずつ追記されると全部捨てていた）
                if o.get("type") != "assistant":
                    continue
                msg = o.get("message") or {}
                u = msg.get("usage") or {}
                if not u:
                    continue
                pin, pout = (1.0, 5.0)
                for alias, p in MODEL_PRICES.items():
                    if alias in (msg.get("model") or ""):
                        pin, pout = p
                        break
                cost += (u.get("input_tokens", 0) * pin
                         + u.get("cache_creation_input_tokens", 0) * pin * 1.25
                         + u.get("cache_read_input_tokens", 0) * pin * 0.1
                         + u.get("output_tokens", 0) * pout) / 1_000_000
        _cost_cache[key] = [offset, cost]
    return round(cost, 2)


# ---------- tmux内Claudeの承認待ち・完了プッシュ通知 ----------
# 承認プロンプト（permission確認・AskUserQuestion等の「❯ 1.」選択UI）を画面から検出する
# 選択UI特有の形（行頭の「❯ 1. 」）に限定し、返信本文中の引用「❯ 1.」では誤通知しない。
# さらに近くに「2. 」の選択肢行があることも要求する（_term_notify_loopで確認）
TERM_PROMPT_RE = re.compile(r"^\s*│?\s*❯\s*1\.\s", re.M)
TERM_PROMPT_OPT2_RE = re.compile(r"^\s*│?\s*2\.\s", re.M)

# 許可の確かめ（permission）の箱を画面から読む（iOS 合格条件 343・344。形は 2026-11-15 に v2.1.325 の実物で確かめた）
#   ────────（罫線）
#    Bash command               ← 道具の見出し（Create file・Edit file など）
#    Tip: …                     ← 飛ばす
#    Run shell command          ← 説明（Bash のとき）。Create file・Edit file はここがファイル名
#   ╌╌╌╌╌╌╌╌
#    touch ./a.txt              ← コマンド（Create file は書く中身）
#   ╌╌╌╌╌╌╌╌
#    Do you want to proceed?    ← 問い（Do you want to …）
#    ❯ 1. Yes                   ← 1 で許可（押すとすぐ決まる）
#      …
#      4. No
#    Esc to cancel · Tab to amend  ← Esc で拒否
PERM_DASH_RE = re.compile(r"^\s*╌{8,}")
PERM_OPT_RE = re.compile(r"^\s*│?\s*(?:❯\s*)?(\d+)\.\s+(.*?)\s*│?\s*$")


def _perm_prompt(pane: str) -> dict | None:
    """許可の確かめの箱が画面にいま出ていれば {sig, body, header, question} を返す。無ければ None。
    body は通知の本文（Bash は「Bash: コマンド」と説明、ファイルは「Create file: 名前」）。sig は箱の中身（見出し・コマンド・問い・選択肢）の
    md5 の頭 16 字で、通知とアプリの「許可」「拒否」が、見せた箱と同じ箱にだけ効くようにする（/api/term/permission）"""
    import hashlib
    lines = [ln.strip().strip("│").rstrip() for ln in pane.rstrip("\n").splitlines()]
    idx = next((i for i in range(len(lines) - 1, -1, -1) if TERM_PROMPT_RE.match(lines[i])), None)
    if idx is None:
        return None
    after = lines[idx:idx + 16]
    opts = [m.group(2) for m in (PERM_OPT_RE.match(ln) for ln in after) if m]
    if not opts or not opts[0].startswith("Yes") or not any(re.match(r"No\b", o) for o in opts):
        return None
    if not any("Esc to cancel" in ln for ln in after):
        return None
    qi = next((i for i in range(idx - 1, -1, -1) if lines[i].strip()), None)
    if qi is None or not lines[qi].strip().startswith("Do you want to"):
        return None
    question = lines[qi].strip()
    start = next((i for i in range(qi - 1, -1, -1) if TERM_RULE_RE.match(lines[i])), -1)
    block = lines[start + 1:qi]
    dashes = [i for i, ln in enumerate(block) if PERM_DASH_RE.match(ln)]
    first_dash = dashes[0] if dashes else len(block)
    head = [ln.strip() for ln in block[:first_dash] if ln.strip() and not ln.strip().startswith("Tip:")]
    header = head[0] if head else ""
    pre = head[1:]
    inner = [ln.strip() for ln in block[dashes[0] + 1:dashes[1]] if ln.strip()] if len(dashes) >= 2 else []
    if header.endswith(" command") and inner:
        body = f"{header[:-len(' command')]}: {inner[0]}" + (f"\n{pre[0]}" if pre else "")
    elif header and pre:
        body = f"{header}: {pre[0]}"
    else:
        body = question
    sig = hashlib.md5("\n".join([header] + pre + inner + [question] + opts).encode()).hexdigest()[:16]
    return {"sig": sig, "body": body[:160], "header": header, "question": question}

# ---------- 番号なし選択ダイアログの検知 ----------
# auto modeセットアップ（「❯ Also scan shell history [ ]」）や設定の保存確認
# （「❯ Looks good — save it」）のように、選択肢に番号が付かないダイアログは
# 上のTERM_PROMPT_REでは拾えず、JSONLにも一切書かれない（Claude Code本体の
# TUI画面のため）。処理が止まったことに気付けるよう、画面から直接検知する。
#
# 判定の要:「モーダルダイアログが開いている間は入力欄が消える」（v2.1.230実測。
# 会話中の「❯」引用や入力欄への入力中の文は、入力欄＝罫線に挟まれた❯行が
# 画面に残っているので誤検知しない）
TERM_DIALOG_CURSOR_RE = re.compile(r"^\s*│?\s*❯\s+\S")
TERM_RULE_RE = re.compile(r"^[\s│╭╮╰╯]*─{8,}")


def _pane_dialog(pane: str) -> str:
    """選択ダイアログの表示テキストを返す（無ければ空文字）。
    呼び出し側（_pane_state）で番号付き選択（❯ 1.）のchoice検知が先に効くため、
    実運用でここに来るのは「番号なし」か「番号付きだがカーソルが1以外」
    （/themeで2番選択中など。TERM_PROMPT_REは❯ 1.しか見ない）の画面"""
    lines = pane.rstrip().splitlines()
    has_input, cursor = False, -1
    for i, line in enumerate(lines):
        if not re.match(r"^\s*│?\s*❯", line):
            continue
        if (i > 0 and TERM_RULE_RE.match(lines[i - 1])) or \
                (i + 1 < len(lines) and TERM_RULE_RE.match(lines[i + 1])):
            has_input = True   # 入力欄（罫線に挟まれた❯）＝ダイアログは開いていない
            continue
        if TERM_DIALOG_CURSOR_RE.match(line):
            cursor = i         # 複数あれば最後（画面下部のダイアログ本体）を採る
    if has_input or cursor < 0:
        return ""
    # 表示用にカーソル行の前10行〜画面末尾を切り出す（質問文・説明を含める）。
    # 長大な画面はカードに収まらないので末尾30行まで
    seg = lines[max(0, cursor - 10):]
    while seg and not seg[0].strip():
        seg.pop(0)
    return "\n".join(seg[-30:])


# ---------- /login（認証）画面の検知 ----------
# ログインが切れると会話に「Please run /login · API Error: 401 …」が出て止まる。
# /login を打つと (1)「Select login method」の番号付き選択 → (2) 認証URLと
# 「Paste code here if prompted >」のコード入力、の2画面が出る（v2.1.278実測）。
# (2)は入力欄が「>」で❯が無く、汎用の選択待ち検知では何も出せなかったため、
# 画面から段階を読んで専用カード（URLを開く・コードを貼って送る）を出す
LOGIN_METHOD_OPT_RE = re.compile(r"^\s*❯?\s*([1-9])\.\s+(.+?)\s*$", re.M)


_login_seen: dict = {}  # session名 -> /login画面を最後に見たときの「Please run /login」出現数


def _pane_login(pane: str, name: str = "") -> dict | None:
    """/login の段階を返す。stage: needed（切れているが未実行）/ method（方式選択）/
    code（URLとコード入力）/ error（失敗。Enterで再試行）。該当しなければNone"""
    login = _pane_login_dialog(pane)
    if login:
        _login_seen[name] = pane.count("Please run /login")
        return login
    # 「Please run /login」は再ログイン後も画面に残る（/loginの入力はエコーされない）。
    # /login画面を見た時点の出現数より増えたときだけ「未対応」とみなす
    if pane.count("Please run /login") > _login_seen.get(name, 0):
        return {"stage": "needed"}
    return None


def _pane_login_dialog(pane: str) -> dict | None:
    if "Press Enter to retry" in pane and "Login" in pane:
        # ダイアログ本体は最後の「▔▔▔」罫線より下。見出し「Login」と操作ヒントを除いた
        # 最初の行がエラー文（例: OAuth error: Request failed with status code 400）
        seg = pane[pane.rfind("▔▔▔"):] if "▔▔▔" in pane else pane
        msg = next((l.strip() for l in seg.splitlines()
                    if l.strip() and not l.strip().startswith(("▔", "Login", "Press Enter", "Esc to"))),
                   "ログインに失敗しました")
        return {"stage": "error", "message": msg[:200]}
    if "Paste code here" in pane:
        i = pane.find("https://")
        url = ""
        if i >= 0:
            end = len(pane)
            for stop in ("Hold Shift", "Paste code here"):
                j = pane.find(stop, i)
                if j >= 0:
                    end = min(end, j)
            # Claude Code側で幅に合わせて改行されているので空白類を全部落として繋ぐ
            url = re.sub(r"\s+", "", pane[i:end])
        return {"stage": "code", "url": url}
    if "Select login method" in pane:
        seg = pane[pane.find("Select login method"):]
        opts = [{"n": int(n), "label": re.sub(r"\s+", " ", t)}
                for n, t in LOGIN_METHOD_OPT_RE.findall(seg)]
        return {"stage": "method", "options": opts}
    return None
TERM_NOTIFY_INTERVAL = 7
# session名 -> 今の実行（スピナー）が始まったと観測した時刻（epoch秒）。
# 送信直後の仮表示（エコー）を「この実行が処理している指示」（作業の上に出す）か
# 「この実行の後に処理される指示」（作業の下に出す）か並べ分けるために使う
_running_since: dict[str, float] = {}
_term_watch: dict = {}  # session名 -> {"status": 前回status, "sig": 通知済みプロンプト署名}
_last_view: dict = {}   # session名 -> 会話画面が最後にポーリングした時刻（視聴中は通知抑止）
VIEWING_SECS = 12       # この秒数以内にclaude-logが読まれていれば「画面で見ている」とみなす
# 通知の決め方（2026-11-14 作り直し）。出来事（作業完了・承認待ち）の時刻を覚え、
# その後に一度でも読んだ（アプリがログを読んだ・Mac の端末で操作した）なら送らない。読まれないまま待ち時間が過ぎたら送る
# （Rocket.Chat の「少し待って未読なら送る」、Mattermost の「表示中なら送らない」と同じ考え）
DONE_DELAY_SECS = 30    # 作業完了は 30 秒待つ
ASK_DELAY_SECS = 8      # 承認待ち・選択待ちは急ぐので、開いているアプリが読みに来る間（長いポーリングは変化ですぐ返る）だけ待つ
MAC_VIEW_SECS = 20      # Mac の端末（tmux に付いた端末）で最後に操作してからこの秒数以内なら、Mac で見ているとみなす


def _last_claude_snippet(jsonl: str) -> str:
    """通知本文用に、最後のClaude発言をそのまま返す（Pushペイロード上限を考慮して600字まで）"""
    try:
        msgs, *_ = _parse_session_jsonl(Path(jsonl), max_bytes=60_000)
        for m in reversed(msgs):
            if m["role"] == "claude" and m["text"].strip():
                t = m["text"].strip()
                return t[:600] + ("…" if len(t) > 600 else "")
    except Exception:
        pass
    return ""


def _tmux_client_activity() -> dict:
    """会話（tmux のセッション）ごとに、付いている端末が最後に操作された時刻（epoch 秒）。付いていなければ無い"""
    act: dict = {}
    for line in run([TMUX, "list-clients", "-F", "#{client_session}\t#{client_activity}"], quiet=True).splitlines():
        name, _, t = line.partition("\t")
        try:
            act[name] = max(act.get(name, 0.0), float(t))
        except ValueError:
            pass
    return act


def _term_notify_loop():
    import hashlib
    import time
    while True:
        try:
            mac_act = _tmux_client_activity()
            for s in _term_claude_sessions():
                w = _term_watch.setdefault(s["name"],
                                           {"status": s["status"], "sig": "", "limit": ""})
                # 利用上限は画面を見ていても手を打てないと進まない（Mac側で
                # /usage-credits 等が要る）ので、視聴中でも1回だけ通知する。
                # 同じ文言では鳴らさないよう、文言そのものを署名に使う
                lim = s.get("limit")
                lim_sig = lim["message"] if lim and lim["kind"] == "hit" else ""
                if lim_sig and lim_sig != w.get("limit"):
                    acts = " / ".join(a["cmd"] for a in lim["actions"])
                    push_send({"title": f"上限到達: {s['title']}", "kind": "上限到達", "conv": s["title"],
                               "body": lim["message"] + (f"\n選択肢: {acts}" if acts else ""),
                               "url": f"/?open=term:{s['name']}",
                               "tag": f"term-limit-{s['name']}"})
                w["limit"] = lim_sig
                # ログイン切れは放置すると全セッションが止まる。視聴中でも1回通知し、
                # /login を打ったら（needed以外の段階になったら）通知済みを解除する
                login = s.get("login")
                need = bool(login and login["stage"] == "needed")
                if need and not w.get("login"):
                    push_send({"title": f"ログインが必要: {s['title']}", "kind": "ログインが必要", "conv": s["title"],
                               "body": "Claude Codeのログインが切れています。会話画面の"
                                       "「/login を実行」からスマホだけで再ログインできます",
                               "url": f"/?open=term:{s['name']}",
                               "tag": f"term-login-{s['name']}"})
                    print(f"[term-notify] ログイン切れ {s['name']}", flush=True)
                w["login"] = need
                # 見ているか・出来事の後に読んだか。アプリは会話画面のログ（claude-log）を読んだ時刻、
                # Mac は tmux に付いた端末で最後に操作した時刻
                now = time.time()
                seen_at = max(_last_view.get(s["name"], 0), mac_act.get(s["name"], 0))
                viewing = now - _last_view.get(s["name"], 0) < VIEWING_SECS or now - mac_act.get(s["name"], 0) < MAC_VIEW_SECS
                pane = run([TMUX, "capture-pane", "-p", "-t", _tgt(s['name'])])
                m = TERM_PROMPT_RE.search(pane)
                if m and not TERM_PROMPT_OPT2_RE.search(pane[m.end():m.end() + 600]):
                    m = None  # 選択肢2が続かないものは選択UIとみなさない
                sig = w["sig"]
                ask = None   # (署名, 題, 本文, 足す中身)
                if m:
                    # プロンプト直前の質問行を本文にし、その署名で同一プロンプトの再通知を防ぐ。
                    # 許可の確かめの箱なら、本文は何を許可するか（コマンド・ファイル）にし、通知に「許可」「拒否」を付ける（iOS 343・344）
                    lines = [re.sub(r"[│╭╮╰╯─┃═║]", " ", l).strip()
                             for l in pane[:m.start()].splitlines()]
                    lines = [l for l in lines if l]
                    perm = _perm_prompt(pane)
                    body = perm["body"] if perm else (lines[-1] if lines else "承認待ちの操作があります")[:120]
                    extra = {"kind": "承認待ち"}
                    if perm:   # 許可の確かめの箱だけ、ボタンを付け、集中モードの間も出す（344・346。番号つきの質問は急ぎにしない。343〜347 の仮定 (d)、レビュー 142 の違反 1）
                        extra.update(category="RC_PERM", perm_sig=perm["sig"], urgent=True)
                    ask = (hashlib.md5((s["name"] + (perm["sig"] if perm else body)).encode()).hexdigest(),
                           f"承認待ち: {s['title']}", body, extra)
                elif s.get("dialog"):
                    # 番号なし選択ダイアログ（auto modeセットアップ等）。本文は罫線・枠だけの行を飛ばして最初の文らしい行
                    body = next((l.strip() for l in s["dialog"].splitlines()
                                 if l.strip() and re.search(r"\w", l)),
                                "選択ダイアログが表示されています")[:120]
                    ask = (hashlib.md5((s["name"] + "dlg" + body).encode()).hexdigest(), f"選択待ち: {s['title']}", body,
                           {"kind": "選択待ち"})
                if ask:
                    new_sig, title, body, extra = ask
                    if new_sig != w["sig"]:
                        if w.get("ask_sig") != new_sig:   # 初めて見つけた。出た時刻を覚える
                            w["ask_sig"], w["ask_at"] = new_sig, now
                        if viewing or seen_at > w["ask_at"]:
                            sig = new_sig   # 見ている間に出た・出た後に読んだ → 画面で伝わった。後からも送らない
                        elif now - w["ask_at"] >= ASK_DELAY_SECS:
                            r = push_send({"title": title, "body": body, "conv": s["title"], **extra,
                                           "url": f"/?open=term:{s['name']}",
                                           "tag": f"term-ask-{s['name']}"})
                            print(f"[term-notify] {title[:4]} {s['name']}: sent={r.get('sent')} body={body[:40]!r}", flush=True)
                            sig = new_sig
                elif w["status"] == "running" and s["status"] == "idle":
                    # 画面ベースの実行中判定は生成中でも数秒静止すると一瞬idleに
                    # 見えることがある（実測）。1周期置いて次もidleなら完了とみなす。完了の時刻はここ
                    w["done_pending"] = True
                    w["done_at"] = now
                elif s["status"] == "idle" and w.get("done_pending"):
                    sig = ""
                    done_at = w.get("done_at", now)
                    if viewing or seen_at > done_at:
                        # 見ている間に終わった・終わった後に読んだ → 画面で伝わった。送らない
                        w["done_pending"] = False
                        w.pop("done_at", None)
                    elif now - done_at >= DONE_DELAY_SECS:
                        w["done_pending"] = False
                        w.pop("done_at", None)
                        # 最後の発言を本文に。質問で終わっていれば「回答待ち」として出す
                        snippet = (next((m["text"][:160] for m in reversed(codex_sessions.parse(s["jsonl"])[0]) if m["role"] == "claude"), "") if s.get("provider") == "codex" else _last_claude_snippet(s["jsonl"])) or s["title"]
                        asking = bool(re.search(r"[？?]\s*$", snippet))
                        push_send({"title": f"{'回答待ち' if asking else '作業完了'}: {s['title']}",
                                   "kind": "回答待ち" if asking else "作業完了", "conv": s["title"],
                                   "category": "RC_REPLY",   # 通知の「返信」（iOS 345）
                                   "body": snippet,
                                   "url": f"/?open=term:{s['name']}",
                                   "tag": f"term-done-{s['name']}"})
                elif s["status"] == "running":
                    w["done_pending"] = False
                    w.pop("done_at", None)
                if not ask:   # 承認待ちが消えたら、出た時刻を捨てる（同じ文がまた出たら新しい出来事として数える）
                    w.pop("ask_sig", None)
                    w.pop("ask_at", None)
                # 作業が再開されたら署名をリセット（次に同文のプロンプトが出ても通知する）
                w["status"], w["sig"] = s["status"], ("" if s["status"] == "running" else sig)
        except Exception:
            pass  # 通知は補助機能。監視ループは何があっても止めない
        time.sleep(TERM_NOTIFY_INTERVAL)


@app.on_event("startup")
def start_term_notify():
    threading.Thread(target=_term_notify_loop, daemon=True).start()


def _mark_superseded(msgs: list) -> None:
    """間に本人の発言（me/ask/compact）を挟まずに続く Claude の返答で、書き出し 30 字が同じ
    ものは、後の方が書き直しとみなして前の方に superseded=True を付ける（10 分以内のみ）"""
    last = None   # 直前の Claude の返答（間に本人の発言が無いもの）
    for m in msgs:
        role = m.get("role")
        if role in ("me", "ask", "compact"):
            last = None
            continue
        if role != "claude":
            continue
        head = " ".join(m["text"].split())[:30]
        if last is not None and len(head) >= 20 and \
                " ".join(last["text"].split())[:30] == head and \
                _at_diff_secs(last.get("at", ""), m.get("at", "")) <= 600:
            last["superseded"] = True
        last = m


def _at_diff_secs(a: str, b: str) -> float:
    try:
        return abs((datetime.datetime.fromisoformat(b) - datetime.datetime.fromisoformat(a)).total_seconds())
    except Exception:
        return 1e9


def _jsonl_ts_local(ts: str) -> str:
    # JSONLのtimestampはUTC。ローカルISOにする
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")) \
            .astimezone().isoformat(timespec="seconds")
    except Exception:
        return ""


def _tool_detail(inp: dict) -> str:
    for k in ("command", "file_path", "pattern", "path", "url", "query",
              "description", "prompt", "skill"):
        v = inp.get(k)
        if v:
            return str(v)[:100]
    return str(inp)[:100]


# Claude Codeは複数行のテキストを貼り付け扱いにして <pasted_content id="..."> で包んで
# JSONLに記録する（Remote Codeから改行入りの指示を送ると必ずこうなる）。
# 「<で始まる＝システム注入」の除外に巻き込まれて本人の発言が消え、送信直後の
# 仮表示も一致せず「処理待ち」のまま残っていた（2026-09-20）。包みを外して中身だけ返す
_PASTED_RE = re.compile(r'<pasted_content id="([^"]*)">\n?(.*?)\n?</pasted_content id="\1">',
                        re.S)


def _unwrap_pasted(text: str) -> str:
    return _PASTED_RE.sub(r"\2", text).strip()


_EFFORTS = ("xhigh", "max", "high", "medium", "low", "auto")


_EFFORT_CACHE: dict = {}   # ログのパス → (読んだ大きさ, 見つけたエフォート)


_EFFORT_REC_RE = re.compile(r"<local-command-stdout>Set effort level to (low|medium|high|xhigh|max)\b", re.I)
_MODEL_ID_RE = re.compile(r'"model":"(claude-[^"]+)"')
_BANNER_EFFORT_RE = re.compile(r"with (low|medium|high|xhigh|max) effort", re.I)


def _effort_in(text: str) -> str:
    """/effort の実行結果の記録（<local-command-stdout>Set effort level to X）だけを拾う。
    会話の中で「Set effort level to」と書いただけの文は拾わない（記録の後の言及で値が入れ替わった。レビュー 60）"""
    ms = list(_EFFORT_REC_RE.finditer(text))
    return ms[-1].group(1).lower() if ms else ""


def _default_effort(model_id: str = "", banner: dict | None = None) -> str:
    """記録が無いときのエフォート: 起動の案内の「with X effort」→ 設定のモデルごとの指定（modelSettings[モデル].effortLevel）→ 全体の effortLevel。
    設定には全体の high とは別に Opus 5.5 だけ xhigh の指定があり、全体だけ見て high と出た（レビュー 60）"""
    if banner and banner.get("model"):
        m = _BANNER_EFFORT_RE.search(banner["model"])
        if m:
            return m.group(1).lower()
    try:
        st = json.loads((Path.home() / ".claude" / "settings.json").read_text())
    except Exception:
        return ""
    if model_id:
        v = ((st.get("modelSettings") or {}).get(model_id) or {}).get("effortLevel")
        if v in _EFFORTS:
            return v
    v = st.get("effortLevel")
    return v if v in _EFFORTS else ""


def _session_effort(fp: Path, chunk: int = 400_000, max_scan: int = 60_000_000) -> str:
    """セッションの推論の強さ（/effort）。最後の「Set effort level to …」の記録、無ければ設定の effortLevel。
    iOS アプリのモデルのメニューと状態行で今の値を出すため。長い会話では記録が末尾より前にあるので、末尾から前へさかのぼって探し、
    見つけた値と読んだ大きさを覚えて、次からは増えた分だけ読む（末尾 400KB だけ見て設定の値を返し、xhigh の会話に high と出た。2026-11-10）"""
    try:
        size = fp.stat().st_size
        key = str(fp)
        cached = _EFFORT_CACHE.get(key)
        found = ""
        with open(fp, "rb") as f:
            if cached and cached[0] <= size:
                start = max(0, cached[0] - 64)   # 前回の続きから（境目をまたぐ記録のため少し戻る）
                f.seek(start)
                found = _effort_in(f.read().decode("utf-8", "replace")) or cached[1]
            else:
                end = size
                while end > 0 and size - end < max_scan and not found:
                    start = max(0, end - chunk)
                    f.seek(start)
                    found = _effort_in(f.read(end - start + 64).decode("utf-8", "replace"))
                    end = start
        _EFFORT_CACHE[key] = (size, found)
        if found:
            return found
        # 記録が無い: 会話のモデル（ログの末尾の "model":"claude-…"）に合う設定を見る
        with open(fp, "rb") as f:
            f.seek(max(0, size - chunk))
            ids = _MODEL_ID_RE.findall(f.read().decode("utf-8", "replace"))
        return _default_effort(ids[-1] if ids else "")
    except OSError:
        pass
    return _default_effort()


# ---- 会話画面の「出来事」（本人 2026-11-11 の選定: 基本は出すか畳んで出す。捨てるのは中身の無いものと Claude への前置きだけ）----
# 役割 event: {"role": "event", "kind", "title", "text", "fold"(畳んで出すか), "at"}。頼んだ相手（claude-log の events=1）にだけ返す。
# 頼まない古いアプリ・PWA は今までどおり（知らない役割を生の文字で出してしまうため）
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _ev(kind: str, title: str, text: str, at: str, fold: bool = True) -> dict:
    return {"role": "event", "kind": kind, "title": title, "text": text, "fold": fold, "at": at}


def _tag(text: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", text, re.S)
    return m.group(1).strip() if m else ""


def _tag_events(text: str, at: str, seen_tasks: set) -> list:
    """本人の発言の形で記録される Claude Code の出来事（< で始まる文）。
    9 スラッシュコマンド・10 その出力・11 バックグラウンドのタスク完了（すべて畳んで出す）"""
    if "<command-name>" in text[:300]:
        name, args = _tag(text, "command-name"), _tag(text, "command-args")
        return [_ev("command", "コマンド", f"{name} {args}".strip(), at)] if name else []
    if text.startswith("<bash-input>"):
        return [_ev("command", "コマンド", "! " + _tag(text, "bash-input"), at)]
    if text.startswith(("<local-command-stdout>", "<local-command-stderr>", "<bash-stdout>", "<bash-stderr>")):
        body = _ANSI_RE.sub("", re.sub(r"</?(local-command-std(out|err)|bash-std(out|err))>", "", text)).strip()
        return [_ev("command-output", "コマンドの出力", body[:3000], at)] if body else []
    if text.startswith("<task-notification>"):
        tid = _tag(text, "task-id")
        if tid and tid in seen_tasks:
            return []
        seen_tasks.add(tid)
        summary = _tag(text, "summary") or _tag(text, "status") or "完了"
        result = _tag(text, "result")
        body = summary + (("\n\n" + result[:3000]) if result else "")
        return [_ev("task", "バックグラウンドのタスク完了", body, at)]
    return []


def _attachment_event(a: dict, at: str) -> dict | None:
    """12 フックの差し戻し・13 フックの知らせ・14 返事の催促（畳んで出す）"""
    t = a.get("type") or ""
    if t == "silent_turn_reminder":
        body = (a.get("text") or "").strip()
        return _ev("nudge", "返事の催促", body, at) if body else None
    if t.startswith("hook_"):
        name = (a.get("hookName") or a.get("hookEvent") or "").split(":")[0]
        if t == "hook_blocking_error":
            be = a.get("blockingError")
            body = be.get("blockingError") if isinstance(be, dict) else be
            kind, title = "hook-block", f"{name} のフックの差し戻し"   # 括弧書きにしない（条件 91、レビュー 69）
        else:
            body = a.get("content") or a.get("stdout")
            kind, title = "hook", f"{name} のフックの知らせ"
        body = _ANSI_RE.sub("", str(body or "")).strip()
        return _ev(kind, title, body[:3000], at) if body else None
    return None


def _system_event(o: dict, at: str) -> dict | None:
    """16 返答にかかった時間・17 圧縮のお知らせ（出す）。そのほかの中身のあるお知らせは畳んで出す"""
    st = o.get("subtype")
    if st == "turn_duration":
        sec = int(round((o.get("durationMs") or 0) / 1000))
        txt = f"{sec // 60} 分 {sec % 60} 秒" if sec >= 60 else f"{sec} 秒"
        # messageCount は会話の始めからの通算なので出さない
        return _ev("duration", "返答にかかった時間", txt, at, fold=False)
    if st in ("stop_hook_summary", "compact_boundary"):   # フックが走った一覧・圧縮の印（区切りは compact で出す）
        return None
    body = _ANSI_RE.sub("", str(o.get("content") or "")).strip()
    if not body:
        return None
    return _ev("info", "お知らせ", body[:3000], at, fold=(st != "informational"))


def _tool_result_text(content) -> str:
    """15 ツールの結果の中身（ツールの行を開いたときに出す）。長いものは頭だけ"""
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                parts.append(c.get("text", "") if c.get("type") == "text" else "[画像]" if c.get("type") == "image" else "")
        content = "\n".join(p for p in parts if p)
    text = _ANSI_RE.sub("", str(content or "")).strip()
    return text[:1200] + ("…" if len(text) > 1200 else "")


def _parse_session_jsonl(fp: Path, max_bytes: int = 400_000, sidechain: bool = False, events: bool = False):
    # 末尾max_bytesだけ読む（長大セッション対策）。先頭の欠け行は読み捨て
    size = fp.stat().st_size
    with open(fp, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            f.readline()
        data = f.read().decode("utf-8", "replace")
    msgs, activity = [], []
    model = ""  # 最後のassistantメッセージのモデル（fable/opus等の別名で返す）
    ctx = 0     # 最後のassistantメッセージのコンテキスト使用トークン
    resolved = set()  # 結果が返ってきたtool_useのid（実行中判定に使う）
    tool_msgs: dict = {}     # tool_useのid → ツールの行（結果の中身を付ける。events のときだけ）
    ask_msgs: dict = {}      # AskUserQuestion の tool_use の id → 質問の行（取り消しの印 cancelled を付ける。iOS アプリの条件 320）
    seen_tasks: set = set()  # バックグラウンドのタスク完了は queue と user の両方に残るので 1 回だけ
    for line in data.splitlines():
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("type") == "assistant":
            mid = (o.get("message") or {}).get("model") or ""
            for alias in ("fable", "opus", "sonnet", "haiku"):
                if alias in mid:
                    model = alias
                    break
            # 文脈の量は assistant の usage から（11-10 に「Set model to」の分岐を足したときに、この 4 行がその分岐の中に入り、
            # 文脈の量がいつも 0 になっていた。レビュー 69 の指摘で戻した）
            u = (o.get("message") or {}).get("usage") or {}
            t = (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                 + u.get("cache_creation_input_tokens", 0))
            if t:
                ctx = t
        elif o.get("type") == "user" and "Set model to" in line:
            # /model で切り替えた直後は次の返答まで assistant の model が古いまま。切り替えの記録（local-command-stdout）からも拾う
            low = line.lower()
            i = low.find("set model to")
            for alias in ("fable", "opus", "sonnet", "haiku"):
                if alias in low[i:i + 80]:
                    model = alias
                    break
        # sidechain=Trueはサブエージェント自身のJSONL（全レコードがisSidechain）を読む用
        if (o.get("isSidechain") and not sidechain) or o.get("isMeta"):
            continue
        at = _jsonl_ts_local(o.get("timestamp", ""))
        if events and o.get("type") == "attachment":
            ev = _attachment_event(o.get("attachment") or {}, at)
            if ev:
                msgs.append(ev)
            continue
        if events and o.get("type") == "system":
            ev = _system_event(o, at)
            if ev:
                msgs.append(ev)
            continue
        # 実行中に送られたメッセージはuserエントリではなくqueue-operationとして
        # 記録される（通常のuserエントリは作られない）。時系列どおりログに載せる
        if o.get("type") == "queue-operation":
            qtext = _unwrap_pasted(o.get("content") or "")
            # userエントリと同様、task-notification等のシステム注入（<で始まる）は
            # ユーザー発言として表示しない
            if o.get("operation") == "enqueue" and qtext and not qtext.startswith("<"):
                msgs.append({"role": "me", "text": qtext, "at": at, "queued": True})
            elif events and o.get("operation") == "enqueue" and qtext.startswith("<task-notification>"):
                msgs.extend(_tag_events(qtext, at, seen_tasks))
            continue
        content = (o.get("message") or {}).get("content")
        if o.get("type") == "user":
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                for i in content:
                    if isinstance(i, dict) and i.get("type") == "tool_result":
                        resolved.add(i.get("tool_use_id"))
                        # 質問（AskUserQuestion）が答え無しで終わった（アプリの「取り消す」・Mac 側の Esc）。Claude Code は
                        # is_error 付きの「The user doesn't want to proceed with this tool use. …」を返す（2026-11-12 23:23 の記録で確認）。
                        # アプリはこの印でカードを「取り消しました」の形にし、知らせを出す（iOS アプリの条件 320 の仮定 (a)）
                        am = ask_msgs.get(i.get("tool_use_id"))
                        if am is not None and (i.get("is_error") or _tool_result_text(i.get("content")).startswith(
                                "The user doesn't want to proceed")):
                            am["cancelled"] = True
                        tm = tool_msgs.get(i.get("tool_use_id"))
                        if tm is not None:
                            tm["result"] = _tool_result_text(i.get("content"))
                            if i.get("is_error"):
                                tm["error"] = True
                text = "\n".join(i.get("text", "") for i in content
                                 if isinstance(i, dict) and i.get("type") == "text")
            else:
                continue
            text = _unwrap_pasted(text)
            # ツール結果・スラッシュコマンド展開・system-reminder等は表示しない。
            # events のときは、コマンド・その出力・バックグラウンドのタスク完了を出来事として出す
            if text.startswith("<") and events:
                msgs.extend(_tag_events(text, at, seen_tasks))
                continue
            if not text or text.startswith("<"):
                continue
            # コンテキスト圧縮の要約はuser型で記録されるが本人の発言ではない
            # （v2.1.258実測: isCompactSummary付きで "This session is being
            # continued from a previous conversation…" の長文）。「あなた」の
            # 吹き出しにせず、圧縮の区切りとして別扱いで返す
            if o.get("isCompactSummary"):
                msgs.append({"role": "compact", "text": text, "at": at})
                continue
            msgs.append({"role": "me", "text": text, "at": at})
        elif o.get("type") == "assistant" and isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text" and item.get("text", "").strip():
                    # sid: 発言の見出しに出す Claude Code のセッション ID の頭 8 文字（tmux の名前はアプリが知っている）
                    msgs.append({"role": "claude", "text": item["text"], "at": at, "sid": (o.get("sessionId") or "")[:8]})
                elif item.get("type") == "thinking" and o.get("thinkingDisplay") == "updates" \
                        and item.get("thinking", "").strip():
                    # 作業の途中の一言（「〜を読んでいます。次に〜」）。Claude Code は途中の文を
                    # thinking（thinkingDisplay "updates"）として記録し、ターミナルには出すが text には
                    # 入らない。捨てるとアプリの会話画面にだけ出なかった。ふつうの考え（中身が空）は出さない
                    msgs.append({"role": "claude", "text": item["thinking"].strip(), "at": at, "update": True,
                                 "sid": (o.get("sessionId") or "")[:8]})
                elif item.get("type") == "tool_use":
                    name = item.get("name", "?")
                    inp = item.get("input") or {}
                    # AskUserQuestion（選択式ダイアログ）は折りたたみのツール行でなく
                    # 質問と選択肢をそのまま会話に出す。未回答ならフロントで
                    # タップ回答UIになる（tmux側ダイアログへ数字+Enterを送る）
                    qs = [{"q": q.get("question", ""), "header": q.get("header", ""),
                           "multi": bool(q.get("multiSelect")),
                           # previewは選択の判断材料そのもの（コマンド列・コード例）
                           # なので落とさずフロントへ渡す
                           "options": [{"label": o.get("label", ""),
                                        "desc": o.get("description", ""),
                                        "preview": o.get("preview", "")}
                                       for o in (q.get("options") or [])
                                       if isinstance(o, dict)]}
                          for q in (inp.get("questions") or []) if isinstance(q, dict)] \
                        if name == "AskUserQuestion" else []
                    if qs:
                        am = {"role": "ask", "id": item.get("id"),
                              "questions": qs, "text": qs[0]["q"], "at": at}
                        msgs.append(am)
                        if item.get("id"):
                            ask_msgs[item["id"]] = am
                        activity.append({"kind": "tool", "name": "質問",
                                         "detail": qs[0]["q"][:100], "id": item.get("id")})
                        continue
                    detail = _tool_detail(inp)
                    activity.append({"kind": "tool", "name": name, "detail": detail,
                                     "id": item.get("id")})
                    # 会話ログにもツール実行履歴として残す（フロントで折りたたみ表示）
                    tm = {"role": "tool", "name": name, "detail": detail, "at": at}
                    msgs.append(tm)
                    if events and item.get("id"):
                        tool_msgs[item["id"]] = tm
    # ターン間の通常送信ではuserエントリとqueue-operationが両方残る場合があるため、
    # 同文の正規メッセージが存在するqueue由来エントリは除外する
    real = {m["text"] for m in msgs if m["role"] == "me" and not m.get("queued")}
    msgs = [m for m in msgs if not (m.get("queued") and m["text"] in real)]
    # 同じ書き出しの返答が、間に本人の発言を挟まず続くときは、前の方を「書き直し前」とする。
    # Stop フック（受け身の検査・URL の検査など）が返答を差し戻すと Claude は全文を
    # 書き直して出し直すため、ログには本物の返答が2件並ぶ。
    # フロントはこの印で前の方を折りたたむ
    _mark_superseded(msgs)
    # いま本当に実行中のツール（結果がまだ返っていない最後のtool_use）。無ければNone
    current = None
    if activity and activity[-1].get("id") and activity[-1]["id"] not in resolved:
        current = {"name": activity[-1]["name"], "detail": activity[-1]["detail"]}
    # 回答待ちのAskUserQuestion＝会話の最後がaskで、まだtool_resultが返っていないもの
    pending_ask = None
    if msgs and msgs[-1].get("role") == "ask" and msgs[-1].get("id") not in resolved:
        pending_ask = msgs[-1]
    return msgs, activity, model, ctx, current, pending_ask


# 遡り読み込みは「件数」で頼まれるが、JSONLはツール出力（スクショ等）で1行が
# 数MBになることがあり、末尾を固定バイト数で切ると発言が数件しか入らない。
# 読む範囲を広げても件数が増えないと、フロントは「ここが最初」と打ち切ってしまう
# （125MBのJSONLで全419件中2件しか出ない実例）。件数が足りるまで範囲を広げる。
_tail_bytes: dict[tuple, int] = {}   # (パス, limit) -> 前回足りたバイト数（毎回の倍々を避ける）
_tail_cache: dict[tuple, tuple] = {}  # (パス, limit, sidechain) -> (size, mtime_ns, 結果)


def _parse_session_tail(fp: Path, limit: int, min_bytes: int = 400_000,
                        sidechain: bool = False, events: bool = False):
    """末尾からlimit件を超えるまで読んでパースする。(_parse_session_jsonlの結果, more)"""
    st = fp.stat()
    ckey = (str(fp), limit, sidechain, events)
    hit = _tail_cache.get(ckey)
    if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
        return hit[2]
    bkey = (str(fp), limit)
    max_bytes = max(min_bytes, limit * 5000, _tail_bytes.get(bkey, 0))
    while True:
        parsed = _parse_session_jsonl(fp, max_bytes=max_bytes, sidechain=sidechain, events=events)
        if len(parsed[0]) > limit or max_bytes >= st.st_size:
            break
        max_bytes *= 2
    _tail_bytes[bkey] = min(max_bytes, st.st_size)
    out = (parsed, len(parsed[0]) > limit)
    if len(_tail_cache) >= 16:
        _tail_cache.clear()
        if len(_tail_bytes) >= 256:
            _tail_bytes.clear()
    _tail_cache[ckey] = (st.st_size, st.st_mtime_ns, out)
    return out


def _jsonl_api_error(fp: Path, max_bytes: int = 80_000) -> str:
    """会話がAPIエラーで終わっているなら、その文言を返す（終わっていなければ空）。

    Claude Codeは上限到達・過負荷を model=<synthetic> / isApiErrorMessage=true の
    assistantレコードとして書き、そこで止まる。サブエージェントは画面を持たない
    ため、止まった理由をUIに出せる唯一の手がかりがこれになる。
    例（実測）: 「You've hit your monthly spend limit · raise it at …」
                「API Error: Overloaded」"""
    try:
        size = fp.stat().st_size
        with open(fp, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    for line in reversed(data.splitlines()):
        if '"assistant"' not in line:
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("type") != "assistant":
            continue
        # 最後のassistantがエラーでなければ、その後も動けていた＝停止理由ではない
        if not o.get("isApiErrorMessage"):
            return ""
        content = (o.get("message") or {}).get("content")
        texts = [i.get("text", "") for i in content
                 if isinstance(i, dict) and i.get("type") == "text"] \
            if isinstance(content, list) else [str(content or "")]
        return " ".join(" ".join(texts).split())[:200]
    return ""


def _session_agents(fp: Path) -> list[dict]:
    """セッションが起動したサブエージェントの状況一覧。
    Claude Codeは <sessionId>/subagents/agent-<id>.jsonl（+ .meta.json）に
    サブエージェントの会話を書く。実行中判定は「結果未返却のtool_useがある」か
    「直近60秒以内に書き込みがある」かで行う（完了後は最終報告テキストで止まる）"""
    import time
    adir = fp.parent / fp.stem / "subagents"
    if not adir.is_dir():
        return []
    out = []
    for jl in adir.glob("agent-*.jsonl"):
        try:
            meta = json.loads((adir / f"{jl.stem}.meta.json").read_text())
        except Exception:
            meta = {}
        mtime = jl.stat().st_mtime
        msgs, _act, _model, _ctx, current, _ask = _parse_session_jsonl(
            jl, max_bytes=30_000, sidechain=True)
        if current:
            cur = f'{current["name"]} {current["detail"]}'.strip()
        else:
            last = next((m for m in reversed(msgs)
                         if m["role"] in ("claude", "tool")), None)
            cur = "" if last is None else (
                f'{last.get("name", "")} {last.get("detail", "")}'.strip()
                if last["role"] == "tool" else last["text"])
        aid = jl.stem.removeprefix("agent-")
        # 中断されたエージェントはtool_useの結果が永遠に返らないため明示的に除く。
        # 1時間以上書き込みが無いものも実行中とはみなさない（親の停止・異常終了）
        interrupted = any(m["role"] == "me" and "[Request interrupted" in m["text"]
                          for m in msgs[-3:])
        running = (bool(current) or time.time() - mtime < 60) \
            and not interrupted and time.time() - mtime < 3600
        # APIエラー（上限到達・過負荷）で止まったものは「終了」と区別する。
        # 報告を返して終わったのか、途中で落ちたのかは見た目で分からない
        err = "" if running else _jsonl_api_error(jl)
        limit = usage_limit.detect(err) if err else None
        out.append({
            "id": aid,
            "type": meta.get("agentType", ""),
            "desc": meta.get("description") or meta.get("agentType") or aid,
            "status": "running" if running else ("failed" if err else "done"),
            "error": err,
            "limited": bool(limit and limit["kind"] == "hit"),
            "updated": datetime.datetime.fromtimestamp(mtime).strftime("%H:%M"),
            "mtime": mtime,
            "cur": cur[:120],
        })
    out.sort(key=lambda a: a["mtime"], reverse=True)
    return [{k: v for k, v in a.items() if k != "mtime"} for a in out[:20]]


@app.get("/api/term/claude-agent-log")
def term_claude_agent_log(session: str, agent: str, limit: int = 200):
    """サブエージェントの会話ログ（読み取り専用）"""
    if not SESSION_RE.match(session):
        raise HTTPException(400, "不正なセッション名")
    if not re.match(r"^[0-9a-f]{4,40}$", agent):
        raise HTTPException(400, "不正なエージェントID")
    info = next((s for s in _term_claude_sessions() if s["name"] == session), None)
    if info is None or info["jsonl"] is None:
        raise HTTPException(404, "このセッションでClaudeが起動していません")
    fp = Path(info["jsonl"])
    jl = fp.parent / fp.stem / "subagents" / f"agent-{agent}.jsonl"
    if not jl.exists():
        raise HTTPException(404, "サブエージェントが見つかりません")
    limit = max(20, min(limit, 1000))
    (msgs, _act, model, _ctx, current, _ask), more = _parse_session_tail(
        jl, limit, min_bytes=200_000, sidechain=True)
    msgs = msgs[-limit:]
    msgs = [{**m, "html": markdown.markdown(
                 m["text"], extensions=["tables", "fenced_code", "nl2br"])}
            if m["role"] == "claude" else m for m in msgs]
    try:
        meta = json.loads((jl.parent / f"agent-{agent}.meta.json").read_text())
    except Exception:
        meta = {}
    return {"desc": meta.get("description", ""), "type": meta.get("agentType", ""),
            "model": model, "current": current, "messages": msgs, "more": more}


# ---------- チームサブエージェント（名前付きで召喚したチームメイト） ----------
# 上の_session_agentsが扱う <sessionId>/subagents/agent-*.jsonl とは別系統。
# Agentツールにnameを付けて召喚したチームメイト（SendMessageで会話できる側）は、
# 親と同じプロジェクトdirに独立したUUID名のJSONLを持ち、各メッセージレコードに
# agentName（例 "kani-floor"）と teamName（例 "session-a0c3205a" = 親セッションIDの
# 先頭8桁）が入る。通常セッションのレコードにはagentNameが無い＝これが判別キー。
# tmuxセッションを持たないため通常のセッション一覧（tmux 1本=1セッション）には
# 現れない。このAPIが親セッション名との対応付きで一覧の材料を供給する。

TEAM_NAME_RE = re.compile(r"^session-([0-9a-f]{8})$")
SUBAGENT_WINDOW_SECS = 6 * 3600     # mtimeがこの範囲のJSONLだけ中身を読む
SUBAGENT_WINDOW_MAX = 24 * 3600
SUBAGENT_RUNNING_SECS = 60          # 未解決tool_useが無くてもこの秒数内の更新は稼働中
SUBAGENT_STALE_SECS = 3600          # これ以上更新が無ければ終了扱い
SUBAGENT_PROBE_LINES = 12           # 先頭何行までagentNameを探すか
SUBAGENT_PROBE_LINE_BYTES = 65_536  # 1行あたりの読み取り上限（巨大な貼り付け対策）
SUBAGENT_TITLE_TTL = 30             # ai-title再読の間隔（毎ポーリングでは読まない）
LIVE_VIEW_TTL = 10                  # 親セッション一覧（tmux/ps実行）のキャッシュ秒数。
#                                     各エージェントの状態はキャッシュせず毎回JSONLから読むので、
#                                     ここが古くなって遅れるのは新しい部屋の紐付けだけ

_probe_cache: dict[str, dict | None] = {}              # path → {agent, team} / None
_sub_detail_cache: dict[str, tuple[float, dict]] = {}  # path → (mtime, 明細)
_sub_title_cache: dict[str, tuple[float, str]] = {}    # path → (読んだ時刻, タイトル)
_live_view_cache: list = [0.0, {}, set()]              # [時刻, {親ID: tmux名}, {プロジェクトdir}]


def _head_val(head: str, key: str) -> str:
    # 実データは区切りに空白を入れない書式だが、整形が変わっても拾えるようにする
    m = re.search(rf'"{key}"\s*:\s*"([^"]{{1,64}})"', head)
    return m.group(1) if m else ""


def _probe_subagent(fp: Path) -> dict | None:
    """JSONL先頭を読み、チームサブエージェントなら {"agent","team"} を返す。
    agentName/teamNameは最初のメッセージレコードから入り以後変わらないので、
    結果はパス単位で恒久キャッシュしてよい（100本以上あるdirの走査コスト対策の要）。
    まだ判定に足る行が無い場合（起動直後でmode行しか無い等）は確定させず、
    次のポーリングで読み直す"""
    key = str(fp)
    if key in _probe_cache:
        return _probe_cache[key]
    msg_lines = 0
    try:
        f = open(fp, "rb")
    except OSError:
        return None  # 走査中に消えた等。確定させず次回読み直す
    with f:
        for _ in range(SUBAGENT_PROBE_LINES):
            # readlineに上限を渡し、巨大な貼り付け1行でメモリを食わないようにする
            raw = f.readline(SUBAGENT_PROBE_LINE_BYTES)
            if not raw:
                return None  # ファイルが短い＝まだ判定できないのでキャッシュしない
            head = raw.decode("utf-8", "replace")
            obj = None
            if head.endswith("\n"):
                try:
                    obj = json.loads(head)
                except Exception:
                    obj = None
            if obj is not None:
                agent = obj.get("agentName") or ""
                team = obj.get("teamName") or ""
                typ = obj.get("type") or ""
            else:
                # 上限で切れた行。JSONにならないのでキー名で拾う
                # （agentName/teamNameは本文messageより前に出る）
                agent = _head_val(head, "agentName")
                team = _head_val(head, "teamName")
                typ = _head_val(head, "type")
            if agent:
                _probe_cache[key] = {"agent": agent, "team": team}
                return _probe_cache[key]
            if typ in ("user", "assistant"):
                msg_lines += 1
                if msg_lines >= 2:
                    break  # メッセージ2件ともagentName無し＝通常セッション確定
    _probe_cache[key] = None
    return None


def _sub_title(fp: Path) -> str:
    """サブエージェントの会話タイトル。ターンごとに書き変わるが毎秒読む必要は無い"""
    import time
    now = time.time()
    cached = _sub_title_cache.get(str(fp))
    if cached and now - cached[0] < SUBAGENT_TITLE_TTL:
        return cached[1]
    title = _jsonl_title(fp, max_bytes=60_000)
    _sub_title_cache[str(fp)] = (now, title)
    return title


def _subagent_detail(fp: Path, mtime: float, now: float) -> dict:
    """1体分の状況。mtimeが変わっていなければ前回のパース結果を使い回す"""
    cached = _sub_detail_cache.get(str(fp))
    if cached and cached[0] == mtime:
        d = cached[1]
    else:
        # 末尾だけ読むので、巨大なツール結果1件（大きなファイルのRead等）が
        # 読み取り幅を埋め尽くすとメッセージが1件も取れない。空振りしたときだけ
        # 段階的に広げて読み直す。3MBまで広げても取れなければ諦めて空で返す
        # （一覧は状態とタイトルだけで出せる）
        size = fp.stat().st_size
        for width in (60_000, 500_000, 3_000_000):
            msgs, _act, model, ctx, current, _ask = _parse_session_jsonl(
                fp, max_bytes=width)
            if msgs or width >= size:
                break
        # 直近のアクティビティ: 実行中ツール＞最後のツール実行＞最後のテキスト出力
        last = next((m for m in reversed(msgs) if m["role"] in ("claude", "tool")), None)
        if current:
            cur = f'{current["name"]} {current["detail"]}'
        elif last is None:
            cur = ""
        elif last["role"] == "tool":
            cur = f'{last.get("name", "")} {last.get("detail", "")}'
        else:
            cur = last["text"]
        # 中断されたエージェントはtool_useの結果が永遠に返らないので明示的に除く
        interrupted = any(m["role"] == "me" and "[Request interrupted" in m["text"]
                          for m in msgs[-3:])
        # 画面の吹き出しに出せるのは本人の発話だけ。ツールのdetailには
        # コマンド本文や依頼文がそのまま入るので、発話は say に分けて返す
        # （cur は状態の要約用。吹き出しには使わせない）
        say = last["text"] if (last and last["role"] == "claude") else ""
        # 上限到達・API過負荷で落ちたエージェントは、最後の発話がAPIエラーの文言に
        # なるだけで、席には「報告を返して終わった」のと同じ顔で残る。
        # 止まった理由を状態として持たせて、表示側で停止と分かるようにする
        err = _jsonl_api_error(fp)
        elim = usage_limit.detect(err) if err else None
        d = {"model": model, "context_tokens": ctx, "current_tool": current,
             "cur": " ".join(cur.split())[:120],
             "say": " ".join(say.split())[:160], "messages": len(msgs),
             "interrupted": interrupted, "error": err,
             "limited": bool(elim and elim["kind"] == "hit")}
        _sub_detail_cache[str(fp)] = (mtime, d)
    age = max(0, int(now - mtime))
    # 稼働判定: 結果未返却のtool_useがあるか、直近に書き込みがあるか。
    # 長いツール実行中はログが書かれないため、mtime鮮度だけでは取りこぼす
    if d["error"] and not d["current_tool"]:
        status = "failed"  # 上限到達・API過負荷で落ちた。自力では再開しない
    elif d["interrupted"] or age >= SUBAGENT_STALE_SECS:
        status = "done"
    elif d["current_tool"] or age < SUBAGENT_RUNNING_SECS:
        status = "running"
    else:
        status = "idle"  # 自分の担当を返し終えて次の指示を待っている状態
    return {**d, "title": _sub_title(fp), "status": status, "age": age,
            "cost_usd": _session_cost(fp),
            "updated": datetime.datetime.fromtimestamp(mtime).isoformat(timespec="seconds")}


def _live_view() -> tuple[dict[str, str], set[Path]]:
    """({親セッションID: tmuxセッション名}, 走査対象プロジェクトdir)。
    tmuxとpsを叩くので毎秒ポーリングでは数秒キャッシュする"""
    import time
    now = time.time()
    if now - _live_view_cache[0] < LIVE_VIEW_TTL:
        return _live_view_cache[1], _live_view_cache[2]
    parents, pdirs = {}, set()
    for s in _term_claude_sessions():
        if s.get("jsonl"):
            fp = Path(s["jsonl"])
            parents[fp.stem] = s["name"]
            pdirs.add(fp.parent)
        else:
            pdir = CLAUDE_PROJECTS / _dir_slug(Path(os.path.expanduser(s["path"])))
            if pdir.is_dir():
                pdirs.add(pdir)
    for p in DIRS.values():  # 設定済みdirも見る（親がtmux外で動いている場合の保険）
        pdir = CLAUDE_PROJECTS / _dir_slug(p)
        if pdir.is_dir():
            pdirs.add(pdir)
    _live_view_cache[:] = [now, parents, pdirs]
    return parents, pdirs


_agent_proc_cache: list = [0.0, {}]   # [時刻, {(agentName, teamName): 親セッションID}]
AGENT_PROC_TTL = 10                   # ps一覧のキャッシュ秒数


def _agent_procs() -> dict[tuple[str, str], str]:
    """生きているサブエージェントのプロセスから {(agentName, teamName): 親セッションID}。

    JSONLにはteamNameしか載らず、その8桁は親セッションIDと一致するとは限らない。
    親が `--resume <id>` で再開すると、チーム名は再開後に振られた新しいIDから作られ、
    会話は元のIDのJSONLに書かれ続けるため、ファイル名から親を引くと空振りする
    （親が見つからないチームは表示側で丸ごと落ちる）。プロセスの引数には
    --parent-session-id がそのまま入っているので、そこから対応を作る。
    ここに出ないエージェントは、もうプロセスが無い＝終了している"""
    import time
    now = time.time()
    if now - _agent_proc_cache[0] < AGENT_PROC_TTL:
        return _agent_proc_cache[1]
    out = {}
    for line in run(["/bin/ps", "-axo", "command="]).splitlines():
        if "--agent-name" not in line:
            continue
        name = re.search(r"--agent-name (\S+)", line)
        team = re.search(r"--team-name (\S+)", line)
        parent = re.search(r"--parent-session-id (\S+)", line)
        if name and team:
            out[(name.group(1), team.group(1))] = parent.group(1) if parent else ""
    _agent_proc_cache[:] = [now, out]
    return out


def _norm_team(v: str) -> str:
    """teamName / 親セッションID / その先頭8桁 のどれで来ても teamName に正規化する"""
    v = v.strip().lower()
    if TEAM_NAME_RE.match(v):
        return v
    if re.fullmatch(r"[0-9a-f]{8}", v):
        return f"session-{v}"
    if SESSION_ID_RE.match(v):
        return f"session-{v[:8]}"
    return ""


def _team_subagents(team: str = "", window: int = SUBAGENT_WINDOW_SECS) -> list[dict]:
    """チームサブエージェント一覧。teamを指定するとそのチームだけに絞る"""
    import time
    now = time.time()
    parents, pdirs = _live_view()
    out = []
    for pdir in pdirs:
        files = [f for f in pdir.glob("*.jsonl") if SESSION_ID_RE.match(f.stem)]
        stems = {f.stem[:8]: f.stem for f in files}  # teamNameの8桁から親IDを引く
        for fp in files:
            if fp.stem in parents:
                continue  # tmuxで生きている親セッション自身
            try:
                mtime = fp.stat().st_mtime
            except OSError:
                continue
            if now - mtime > window:
                continue  # 古いJSONLは中身を読まない（走査コスト対策の主役）
            info = _probe_subagent(fp)
            if not info:
                continue
            if team and info["team"] != team:
                continue
            m = TEAM_NAME_RE.match(info["team"])
            parent_id = stems.get(m.group(1), "") if m else ""
            procs = _agent_procs()
            key = (info["agent"], info["team"])
            # チーム名から親を引けないときはプロセスの --parent-session-id を使う
            if not parent_id:
                parent_id = procs.get(key, "")
            try:
                detail = _subagent_detail(fp, mtime, now)
            except OSError:
                continue  # 読んでいる途中に消えた場合はこの1体を落とすだけにする
            # プロセスが残っていないエージェントは終了扱いにして席を空ける。
            # 起動直後はps一覧のキャッシュが追いつかないので、書き込みが
            # 途切れてからだけ判定する（一度消したidを出し直さない表示側があるため）
            if key not in procs and detail["age"] >= SUBAGENT_RUNNING_SECS \
                    and detail["status"] != "failed":
                detail["status"] = "done"  # failedは席に残して停止理由を見せる
            out.append({"id": fp.stem, "agent": info["agent"], "team": info["team"],
                        "parent_session_id": parent_id,
                        "session": parents.get(parent_id, ""),
                        "project": pdir.name, **detail})
    # 稼働中を先に、同じ状態なら更新が新しい順（表示側が上位から順に使える）
    out.sort(key=lambda a: (a["status"] != "running", a["age"], a["agent"]))
    return out


@app.get("/api/term/claude-subagents")
def term_claude_subagents(session: str = "", team: str = "", window: int = 0):
    """Agentツールで召喚されたチームメイト（サブエージェント）の状況。

    session: tmuxセッション名。その親セッションのチームだけに絞る
    team:    teamName（session-xxxxxxxx）/ 親セッションID / その先頭8桁
    window:  mtimeがこの秒数以内のJSONLだけ対象（既定6時間・最大24時間）

    引数なしなら全チーム横断。表示側は毎秒これ1本で全チームを更新できる"""
    if session and not SESSION_RE.match(session):
        raise HTTPException(400, "不正なセッション名")
    window = max(60, min(window or SUBAGENT_WINDOW_SECS, SUBAGENT_WINDOW_MAX))
    filt = ""
    if session:
        parents, _ = _live_view()
        parent_id = next((sid for sid, nm in parents.items() if nm == session), "")
        # 該当セッションが無い/JSONL未作成なら空で返す（毎秒ポーリングを404にしない）
        if not parent_id:
            return {"teams": [], "agents": [], "count": 0, "running": 0, "window": window}
        filt = _norm_team(parent_id)
    elif team:
        filt = _norm_team(team)
        if not filt:
            raise HTTPException(400, "不正なteam指定")
    agents = _team_subagents(filt, window)
    teams: dict[str, dict] = {}
    for a in agents:
        t = teams.setdefault(a["team"], {
            "team": a["team"], "session": a["session"],
            "parent_session_id": a["parent_session_id"],
            "project": a["project"], "count": 0, "running": 0, "agents": []})
        t["agents"].append(a)
        t["count"] += 1
        t["running"] += a["status"] == "running"
    return {"teams": list(teams.values()), "agents": agents, "count": len(agents),
            "running": sum(a["status"] == "running" for a in agents), "window": window}


@app.get("/api/term/claude-team-log")
def term_claude_team_log(id: str, project: str = "", limit: int = 200):
    """チームサブエージェントの会話ログ。読み取り専用。

    id:      /api/term/claude-subagents の id（そのままJSONLのファイル名）
    project: 同じく project（~/.claude/projects 配下のフォルダ名）

    サブエージェントはtmuxを持たないので送信の口は無い。返す形は
    claude-log に合わせ、同じ描画で読めるようにする"""
    if not SESSION_ID_RE.match(id):
        raise HTTPException(400, "不正なエージェントID")
    if project and not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", project):
        raise HTTPException(400, "不正なプロジェクト名")
    # 開けるのは走査対象のプロジェクトdirの中だけ。名前もUUIDに限ってあるので、
    # 相対パスでallowlistの外へ抜けることはない
    _parents, pdirs = _live_view()
    fp = next((d / f"{id}.jsonl" for d in pdirs
               if (not project or d.name == project)
               and (d / f"{id}.jsonl").is_file()), None)
    # 先頭にagentNameが無いJSONL（＝ふつうのセッション）はここからは読ませない
    info = _probe_subagent(fp) if fp else None
    if not info:
        raise HTTPException(404, "サブエージェントが見つかりません")
    limit = max(20, min(limit, 3000))
    (msgs, activity, model, ctx, current, _ask), more = _parse_session_tail(fp, limit)
    msgs = msgs[-limit:]
    msgs = [{**m, "html": markdown.markdown(
                 m["text"], extensions=["tables", "fenced_code", "nl2br"])}
            if m["role"] == "claude" else m for m in msgs]
    import time
    detail = _subagent_detail(fp, fp.stat().st_mtime, time.time())
    return {"project": info["agent"], "title": _sub_title(fp), "model": model,
            "status": detail["status"], "messages": msgs, "context_tokens": ctx,
            "cost_usd": _session_cost(fp), "current_tool": current,
            "activity": activity[-30:], "agent": info["agent"],
            "team": info["team"], "readonly": True, "more": more}



@app.get("/api/term/claude-sessions")
def term_claude_sessions(shell: int = 0):
    # limit（利用上限の状態）は一覧のバッジに使うので、ここで落とさない。unread は未読の会話（一覧の「未読」の札。iOS の合格条件 332）
    unread_names = set(unread_mod.load(UNREAD_FILE))
    # background は入力待ちの会話の裏で動いているシェル・モニター・エージェントの数（iOS 条件 350 の「バックグラウンド」の札）。
    # 2026-11-15 に _term_claude_sessions に足したが、この口の欄の選び方に入っておらず、アプリに届いていなかった（2026-12-04）
    rows = [{**{k: s[k] for k in ("name", "title", "path", "status", "updated", "limit", "provider")},
             "background": s.get("background"),
             "unread": s["name"] in unread_names}
            for s in _term_claude_sessions()]
    # Remote Code が作ったシェル（provider "shell"、status "shell"）。Claude も Codex も動いていない物だけ。
    # 頼んだアプリ（?shell=1）にだけ返す。今のアプリ・PWA の一覧は変えない
    if not shell:
        return {"sessions": rows}
    seen = {r["name"] for r in rows}
    titles = _load_titles()
    for sh in _shell_sessions():
        if sh["name"] in seen:
            continue
        rows.append({"name": sh["name"], "title": titles.get(sh["name"]) or sh["name"], "path": sh["path"],
                     "status": "shell", "updated": sh["updated"], "limit": None, "provider": "shell",
                     "command": sh["command"], "unread": sh["name"] in unread_names})
    return {"sessions": rows}


# ---------- シェル（Remote Code が作ったターミナル）と、長いコマンドの終わりの知らせ ----------
# Claude を使わない Mac でも通知が鳴るよう、Remote Code が作ったシェルで 30 秒以上かかったコマンドが終わったら知らせる。
# 前で動いているコマンドは tmux の pane_current_command で見る（シェルの設定は触らない）。

SHELL_NAMES = {"zsh", "bash", "fish", "sh", "dash", "ksh", "tcsh", "csh", "login", "-zsh", "-bash"}
SHELL_DONE: dict = {}   # {"secs": n}。これより長く動いたコマンドの終わりを知らせる（0 で知らせない）。_shell_done_secs で決める


def _shell_done_secs() -> int:
    """審査を通すための機能なので、今の使用感を変えない。
    config の shell_notify_secs が先。無ければ、導入のスクリプトで入れた Mac（auth.json の origin "install"）は 30 秒、
    前から使っている Mac は 0（知らせない）"""
    if "secs" not in SHELL_DONE:
        v = CONFIG.get("shell_notify_secs")
        SHELL_DONE["secs"] = int(v) if v is not None else (30 if AUTH.origin == "install" else 0)
    return SHELL_DONE["secs"]
_shell_busy: dict = {}   # セッション名 → {"command", "since"}


def _shell_sessions() -> list[dict]:
    out, seen = [], set()
    fmt = "#{session_name}\t#{@rc_provider}\t#{pane_current_command}\t#{pane_current_path}\t#{session_activity}"
    for line in run([TMUX, "list-panes", "-a", "-F", fmt], quiet=True).splitlines():
        parts = line.split("\t")
        if len(parts) != 5 or parts[1] != "shell" or parts[0] in seen or _session_hidden(parts[0]):
            continue
        seen.add(parts[0])
        cmd = parts[2]
        try:
            updated = datetime.datetime.fromtimestamp(int(parts[4])).isoformat(timespec="seconds")
        except ValueError:
            updated = datetime.datetime.now().isoformat(timespec="seconds")
        out.append({"name": parts[0], "command": "" if cmd in SHELL_NAMES else cmd,
                    "path": parts[3].replace(str(HOME), "~"), "updated": updated})
    return out


def _shell_notify_loop():
    while True:
        try:
            now = time.time()
            live = set()
            for sh in _shell_sessions():
                name, cmd = sh["name"], sh["command"]
                live.add(name)
                prev = _shell_busy.get(name)
                if cmd and (not prev or prev["command"] != cmd):
                    _shell_busy[name] = {"command": cmd, "since": now}
                elif not cmd and prev:
                    _shell_busy.pop(name, None)
                    secs = int(now - prev["since"])
                    if _shell_done_secs() and secs >= _shell_done_secs():
                        title = _load_titles().get(name) or name
                        push_send({"title": f"コマンドが完了しました: {title}", "kind": "コマンド", "conv": title,
                                   "body": f"{prev['command']}（{secs // 60} 分 {secs % 60} 秒）" if secs >= 60
                                           else f"{prev['command']}（{secs} 秒）",
                                   "url": f"/?open=term:{name}", "tag": f"shell-done-{name}"})
                        print(f"[shell-notify] {name}: {prev['command']} {secs}s", flush=True)
            for name in list(_shell_busy):
                if name not in live:
                    _shell_busy.pop(name, None)
        except Exception as e:   # 知らせは補助。常駐は止めない
            print(f"[shell-notify] 失敗: {e!r}", flush=True)
        time.sleep(3)


@app.on_event("startup")
def start_shell_notify():
    threading.Thread(target=_shell_notify_loop, daemon=True).start()


class ShellNotifyReq(BaseModel):
    secs: int   # 0 で止める。30 など


@app.post("/api/settings/shell-notify")
@_serialized
def settings_shell_notify(req: ShellNotifyReq):
    """長いコマンドの終わりの知らせを止める・戻す。審査を通すための機能なので、Claude にログインした Mac では
    使う人が閉じられるようにする"""
    if req.secs < 0 or req.secs > 3600:
        raise HTTPException(400, "secs は 0〜3600")
    cfg = _cfg_for_update()
    cfg["shell_notify_secs"] = req.secs
    _write_json(BASE / "config.json", cfg, indent=2, newline=True)
    CONFIG["shell_notify_secs"] = req.secs
    SHELL_DONE["secs"] = req.secs
    _FEATURES_CACHE["value"] = None
    return {"ok": True, "secs": req.secs}


# ---------- 過去セッションのアーカイブ（一覧と再開） ----------
# 対象は Claude の履歴にあるフォルダのうち、ホームの下・隠しでない・今もあるもの（_history_folders）と DIRS。
# 前は DIRS だけだったが、iOS が履歴のフォルダや選んだフォルダで始めるようになり、そこで始めた会話が
# 過去の会話に出なくなるため広げた（iOS 合格条件 355）。
# tmuxで生きているセッションのJSONLは通常一覧と重複するため除外する

SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_archive_title_cache: dict[str, tuple[float, str, bool]] = {}  # path → (mtime, title, AIタイトル有無)
_pdir_cwd_cache: dict[str, Path] = {}   # 履歴のフォルダ名 → そこの会話を始めたフォルダ


def _dir_slug(p: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(p))


CWD_RE = re.compile(rb'"cwd":"((?:[^"\\]|\\.)*)"')


def _pdir_cwd(pdir: Path, newest_first: list[Path]) -> Path | None:
    """履歴のフォルダ（~/.claude/projects/<slug>）の会話を始めたフォルダを、JSONL の cwd から引く。
    slug は英数字以外を - にした名前で元に戻せないので読む。途中で cd した先の cwd を採らないよう、
    slug がフォルダ名と一致する cwd だけを採る。見つかったものだけ覚える（始めたフォルダは変わらない）"""
    if pdir.name in _pdir_cwd_cache:
        return _pdir_cwd_cache[pdir.name]
    for f in newest_first[:5]:
        try:
            with open(f, "rb") as fh:
                for _ in range(60):
                    raw = fh.readline(SUBAGENT_PROBE_LINE_BYTES)
                    if not raw:
                        break
                    m = CWD_RE.search(raw)
                    if not m:
                        continue
                    try:
                        cwd = json.loads(b'"' + m.group(1) + b'"')
                    except Exception:
                        continue
                    if _dir_slug(Path(cwd)) == pdir.name:
                        _pdir_cwd_cache[pdir.name] = Path(cwd)
                        return Path(cwd)
        except OSError:
            continue
    return None


def _history_folders() -> list[tuple[Path, float, Path]]:
    """[(始めたフォルダ, そこで最後に会話した時刻, 履歴のフォルダ)] を新しい順に。
    ホームの外（/private/tmp の試験の一時フォルダ等）・隠しフォルダ・消えたフォルダは入れない"""
    out = []
    try:
        pdirs = [d for d in CLAUDE_PROJECTS.iterdir() if d.is_dir()]
    except OSError:
        return []
    for pdir in pdirs:
        mts = {}
        for f in pdir.glob("*.jsonl"):
            if SESSION_ID_RE.match(f.stem):
                try:
                    mts[f] = f.stat().st_mtime
                except OSError:
                    pass
        if not mts:
            continue
        files = sorted(mts, key=mts.get, reverse=True)
        cwd = _pdir_cwd(pdir, files)
        p = _usable_dir(cwd) if cwd else None
        if p is None or _dir_slug(p) != pdir.name:
            continue
        out.append((p, mts[files[0]], pdir))
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def _dir_ref(p: Path) -> str:
    """過去の会話の dir に入れる値: DIRS にあればそのキー（PWA と前の作りのまま）、無ければ ~/… の場所"""
    rp = p.resolve()
    for k, v in DIRS.items():
        if v.resolve() == rp:
            return k
    return _tilde(rp)


def _dir_from_ref(ref: str, must_exist: bool = True) -> Path:
    """dir の値（DIRS のキーか ~/… の場所）からフォルダへ。場所はホームの下・隠しでないものだけ"""
    if ref in DIRS:
        return DIRS[ref]
    if ref.startswith("~") or ref.startswith("/"):
        home = HOME.resolve()
        p = Path(os.path.expanduser(ref)).resolve()
        if (p == home or home in p.parents) and not any(
                part.startswith(".") for part in p.relative_to(home).parts) and (p.is_dir() or not must_exist):
            return p
    raise HTTPException(400, "不正なディレクトリ")


def _archive_files() -> list[tuple[str, Path]]:
    """(dir の値, JSONLパス) の一覧。履歴のフォルダ（ホームの下・隠しでない・今もある）と DIRS が対象"""
    out = []
    seen = set()
    targets = [(_dir_ref(p), pdir) for p, _mt, pdir in _history_folders()]
    targets += [(key, CLAUDE_PROJECTS / _dir_slug(p)) for key, p in DIRS.items()]
    for key, pdir in targets:
        if pdir in seen:
            continue
        seen.add(pdir)
        if pdir.is_dir():
            # サブエージェント（Agentツールで召喚した相手）のJSONLは過去セッション
            # ではない。同じプロジェクトdirに並ぶので、ここで落とさないと
            # 一覧が「本人が始めた覚えのない会話」で埋まる
            out += [(key, f) for f in pdir.glob("*.jsonl")
                    if SESSION_ID_RE.match(f.stem) and not _probe_subagent(f)]
    return out


@app.get("/api/claude/archive")
def claude_archive(month: str = ""):
    if month and not re.match(r"^\d{4}-\d{2}$", month):
        raise HTTPException(400, "monthはYYYY-MM形式")
    live = {s["jsonl"] for s in _term_claude_sessions() if s.get("jsonl")}
    files = [(k, f) for k, f in _archive_files() if str(f) not in live]
    months = sorted({datetime.datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m")
                     for _, f in files}, reverse=True)
    month = month or (months[0] if months else "")
    items = []
    for key, f in files:
        mt = f.stat().st_mtime
        upd = datetime.datetime.fromtimestamp(mt)
        if upd.strftime("%Y-%m") != month:
            continue
        cached = _archive_title_cache.get(str(f))
        if cached and cached[0] == mt:
            title, ai = cached[1], cached[2]
        else:
            title, ai = _jsonl_title_info(f)
        _archive_title_cache[str(f)] = (mt, title, ai)
        # name: 一覧に出すフォルダの名前（DIRS のキーか、フォルダの名前。ホームは ~ でなくフォルダの名前で、最近のフォルダとそろえる。iOS 条件 355、レビュー 145 の気づき 6）
        items.append({"id": f.stem, "dir": key, "name": key if key in DIRS else (Path(os.path.expanduser(key)).name or "~"), "title": title,
                      "updated": upd.isoformat(timespec="seconds"),
                      "thin": not ai})
    # 中身のあるセッションを先に、その中では新しい順。使い捨て（AIタイトルが
    # 付く前に終わったもの）は消さずに後ろへ回す
    items.sort(key=lambda x: x["updated"], reverse=True)
    items.sort(key=lambda x: x["thin"])
    return {"month": month, "months": months, "sessions": items}


@app.get("/api/claude/archive/log")
def claude_archive_log(id: str, dir: str, limit: int = 500):
    """アーカイブされたセッションの会話ログ（読み取り専用・tmux不要）"""
    base = _dir_from_ref(dir, must_exist=False)
    if not SESSION_ID_RE.match(id):
        raise HTTPException(400, "不正なセッションID")
    fp = CLAUDE_PROJECTS / _dir_slug(base) / f"{id}.jsonl"
    if not fp.exists():
        raise HTTPException(404, "セッションが見つかりません")
    limit = max(20, min(limit, 3000))
    (msgs, _activity, model, _ctx, _current, _ask), more = _parse_session_tail(fp, limit)
    msgs = msgs[-limit:]
    msgs = [{**m, "html": markdown.markdown(
                 m["text"], extensions=["tables", "fenced_code", "nl2br"])}
            if m["role"] == "claude" else m for m in msgs]
    return {"title": _jsonl_title(fp), "model": model,
            "messages": msgs, "more": more}


class ResumeReq(BaseModel):
    id: str
    dir: str


@app.post("/api/claude/resume")
def claude_resume(req: ResumeReq):
    """過去セッションを新しいtmuxセッションで再開する（claude --resume）"""
    cwd = _dir_from_ref(req.dir)
    if not SESSION_ID_RE.match(req.id):
        raise HTTPException(400, "不正なセッションID")
    jsonl = CLAUDE_PROJECTS / _dir_slug(cwd) / f"{req.id}.jsonl"
    if not jsonl.exists():
        raise HTTPException(404, "セッションが見つかりません")
    # すでにtmux上で開いているなら新規に作らずそちらを返す
    for s in _term_claude_sessions():
        if s.get("jsonl") == str(jsonl):
            return {"ok": True, "name": s["name"], "existing": True}
    name = _auto_session_name(req.dir if req.dir in DIRS else (cwd.name or "home"))
    _forget_session_name(name)   # 使い回す名前の前の記録を捨てる（349。レビュー 142 の違反 4）
    _spawn_session(name, cwd, claude=False)
    run([TMUX, "send-keys", "-t", _tgt(name), "-l", "--", f"{CLAUDE_BIN} --resume {req.id}"])
    run([TMUX, "send-keys", "-t", _tgt(name), "Enter"])
    return {"ok": True, "name": name, "existing": False}


def _ask_review_flat(flat: str) -> bool:
    """空白を除いたダイアログの本文が、回答の送信の画面か。
    Claude Code 2.1.335 は「Review your answers」と「1. Submit answers / 2. Cancel」、前のバージョンは「Ready to submit your answers?」。
    送信の画面には全部の問いの文が並ぶので、問いの文の一致で今のタブを探すと 1 問目と読み違える
    （に当たり、Claude Code が質問を取り消した）"""
    return ("Readytosubmityouranswers?" in flat or "Reviewyouranswers" in flat
            or ("Submitanswers" in flat and "2.Cancel" in flat))


# AskUserQuestionダイアログの画面状態をtmuxペインから読み取る（tmux実測仕様）。
# タブバー「←  ☒ 色  ☐ 食べ物  ✔ Submit  →」: ☒=回答済み。現在タブはタブの行の背景色（capture-pane -e）で読み、
# 色が読めないときだけ本文の質問文一致で特定。送信の画面は _ask_review_flat。
# 単一選択の選択済みは「1. 赤 ✔」、複数選択のチェックは「2. [✔] 米」の形
def _ask_dialog_state(session: str, questions: list) -> dict:
    # 色つきで 1 回だけ取り込み、色を除いた形も同じ取り込みから作る（2 回取り込むと間に画面が動く）
    esc_pane = run([TMUX, "capture-pane", "-p", "-e", "-t", _tgt(session)])
    esc_lines = esc_pane.splitlines()
    pane = _SGR_RE.sub("", esc_pane)
    lines = pane.splitlines()
    # cursor: ❯ が指している選択肢番号。previewを持つダイアログは数字キーを
    # 受け付けず ↑/↓ + Enter でしか選べないため、移動量の計算に要る
    state = {"tab": None, "checks": [], "selected": None, "answered": [],
             "cursor": None}
    # タブバー行（☐/☒とSubmitを含む）を特定。会話プロンプト側にも質問文が残る
    # ため、現在タブの判定はタブバーより下（ダイアログ本文）だけを検索する
    bar = -1
    for i, line in enumerate(lines):
        if "Submit" in line and ("☐" in line or "☒" in line):
            bar = i
            marks = [c for c in line if c in "☐☒"]
            state["answered"] = [c == "☒" for c in marks[:len(questions)]]
    body = "\n".join(lines[bar + 1:]) if bar >= 0 else pane
    flat = re.sub(r"\s+", "", body)
    colored = _ask_current_tab(esc_lines[bar]) if 0 <= bar < len(esc_lines) else None
    # タブの行が見えないとき（bar < 0）は本文が会話全体になるので、窓の下の選択肢の行だけで見る
    if colored == "submit" or (_ask_review_flat(flat) if bar >= 0 else _ask_review_bottom(lines)):
        state["tab"] = "submit"
        return state
    if isinstance(colored, int) and colored < len(questions):
        state["tab"] = colored
    for i, q in enumerate(questions if state["tab"] is None else []):
        qflat = re.sub(r"\s+", "", q.get("q", ""))[:40]
        if qflat and qflat in flat:
            state["tab"] = i
            break
    for line in body.splitlines():
        m = re.match(r"^\s*❯\s*([1-9])\.", line)
        if m:
            state["cursor"] = int(m.group(1))
        m = re.match(r"^\s*[❯↓↑]?\s*([1-9])\.\s*\[✔\]", line)
        if m:
            state["checks"].append(int(m.group(1)))
            continue
        m = re.match(r"^\s*[❯↓↑]?\s*([1-9])\.\s.*✔\s*$", line)
        if m:
            state["selected"] = int(m.group(1))
    return state


# AskUserQuestionのtool_useは、ダイアログが開いている間はJSONLに書かれず
# 回答確定後にまとめて書かれる（v2.1.220実測: 使い捨てセッションで
# ダイアログ表示中のJSONL末尾がユーザーメッセージのままなのを確認）。
# そのためJSONL由来のpending_askが取れない間は、ペインの表示から質問と
# 選択肢を復元して回答UIを成立させる。
# 頭の ↓ ↑ は選択肢の一覧が窓に収まらないときの送りの印（iOS 条件 306・レビュー 101）
_ASK_OPT_RE = re.compile(r"^\s*[❯↓↑]?\s*([1-9])\.\s*(.*)$")
# preview表示の枠（選択肢の右に並ぶ）。ここから右は選択肢の文言ではない
_BOX_RE = re.compile(r"\s*[┌│└├┬┴┼].*$")
_ASK_META_OPTS = ("Type something", "Chat about this")
_ask_pane_cache: dict[str, dict] = {}


def _join_wrapped(parts: list[str]) -> str:
    """ペイン幅での折返し行を連結する。日本語は空白なしで折り返されるため
    そのまま結合し、英単語同士が接するときだけ空白を補う"""
    out = ""
    for p in parts:
        if out and out[-1].isascii() and out[-1].isalnum() \
                and p[:1].isascii() and p[:1].isalnum():
            out += " "
        out += p
    return out


_ASK_ELLIPSIS = ("...", "…")
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


def _ask_current_tab(esc_line: str):
    """色つきのタブの行（capture-pane -e）から今開いているタブを返す。
    CCは今のタブに背景色（48;5;N）を付ける。問いなら番号、Submitなら"submit"、
    分からなければNone（iOS 条件 306・レビュー 99: 本文の一致と「最初の未回答」の
    推定では、チェックせずに次の問いへ進んだとき取り違える）"""
    m = re.search(r"\x1b\[(?:[0-9;]*;)?48;[0-9;]*m|\x1b\[7m", esc_line)
    if not m:
        return None
    rest = esc_line[m.end():]
    # 色の終わり: 背景を戻す 49、反転を戻す 27、全部戻す 0 か空。ESC[39;49m のようにまとめた形も見る
    end = next((s for s in _SGR_RE.finditer(rest)
                if set(s.group(0)[2:-1].split(";")) & {"49", "27", "0", ""}), None)
    seg = _SGR_RE.sub("", rest[:end.start()] if end else rest)
    if "Submit" in seg or "✔" in seg:
        return "submit"
    if "☐" in seg or "☒" in seg:
        before = _SGR_RE.sub("", esc_line[:m.start()])
        return sum(1 for c in before if c in "☐☒")
    return None


def _ask_header_same(a: str, b: str) -> bool:
    """タブの見出しが同じか。片方が「果...」のように切れていれば前方一致で見る。
    22 桁ほどで「…」だけ、18 桁ほどで空になるので、空も何とでも同じとみなす"""
    if a == b:
        return True
    for x, y in ((a, b), (b, a)):
        if not x or x.endswith(_ASK_ELLIPSIS):
            stem = x.rstrip(".…").rstrip()
            if y.startswith(stem):
                return True
    return False


def _ask_header_fuller(a: str, b: str) -> str:
    """同じ見出しの 2 つから、切れていない方（どちらも同じなら長い方）を返す"""
    ca, cb = (not a or a.endswith(_ASK_ELLIPSIS)), (not b or b.endswith(_ASK_ELLIPSIS))
    if ca != cb:
        return b if ca else a
    return a if len(a) >= len(b) else b


def _ask_pane_forget(session: str, mark=None) -> None:
    """画面から選択待ちが読めないときの覚えの扱い。窓が低いとタブの行や選択肢が
    見える範囲から外れる（外側の画面でターミナルを使った後など）。そのたびに捨てると、
    狭い幅で読み直した「果…」などの切れた見出ししか残らないので、会話が先へ進んだ
    とき（会話の記録の末尾が、ダイアログを読み始めたときと違う＝答えて閉じた）だけ
    捨てる。ダイアログが開いている間は Claude が止まっていて記録は増えない。
    時間で捨てる形は、ターミナルに 20 秒以上いると捨てていたのでやめた（iOS 条件 306・レビュー 99）"""
    c = _ask_pane_cache.get(session)
    if c is not None and (mark is None or c.get("mark") != mark):
        _ask_pane_cache.pop(session, None)


def _ask_pane_mark(msgs: list):
    """会話の記録の末尾の目印（役割・時刻・本文の頭）。ダイアログが開いている間は変わらない。
    event の行は頼んだ相手（events=1 のアプリ）にだけ入るので除く（PWA と目印が食い違って覚えを捨て合わないように。レビュー 100）"""
    rest = [m for m in msgs if m.get("role") != "event"]
    if not rest:
        return None
    m = rest[-1]
    return (m.get("role"), m.get("at"), (m.get("text") or "")[:80])


def _ask_pane_state(lines: list[str]) -> tuple[list[int], int | None, int | None]:
    """見えている選択肢の行から（複数選択のチェック、単一選択の選択済み、カーソル）を読む"""
    checks, selected, cursor = [], None, None
    for line in lines:
        m = re.match(r"^\s*❯\s*([1-9])\.", line)
        if m:
            cursor = int(m.group(1))
        m = re.match(r"^\s*[❯↓↑]?\s*([1-9])\.\s*\[✔\]", line)
        if m:
            checks.append(int(m.group(1)))
            continue
        m = re.match(r"^\s*[❯↓↑]?\s*([1-9])\.\s.*✔\s*$", line)
        if m:
            selected = int(m.group(1))
    return checks, selected, cursor


def _ask_pane_from_cache(session: str, lines: list[str], mark=None) -> dict | None:
    """タブの行が見えないときに、覚えている問いから回答待ちの ask を組み立てる。
    今の問いは見えている本文に問いの文（頭か尻の 12 字）があるもので決める。覚えが無い・
    会話が進んだ・どの問いとも合わないときは None（画面ダイアログで出す）"""
    cache = _ask_pane_cache.get(session)
    if not cache or (mark is not None and cache.get("mark") != mark) or not any(cache["qs"]):
        return None
    flat = re.sub(r"\s+", "", "\n".join(lines))
    # ここはタブの行が見えないときの道。本文の文の一致は会話の中の同じ文と取り違えるので、窓の下の選択肢の行で見る
    if _ask_review_bottom(lines) or "Readytosubmityouranswers?" in flat:
        tab = "submit"
    else:
        tab = None
        for i, c in enumerate(cache["qs"]):
            qf = re.sub(r"\s+", "", c["q"]) if c else ""
            if qf and (qf[:12] in flat or qf[-12:] in flat):
                tab = i
                break
        if tab is None:
            # 問いの文も見えないときは、見えている選択肢の名前がそろって入っている問いが 1 つなら、それ
            seen = []
            for line in lines:
                m = _ASK_OPT_RE.match(line)
                if m:
                    label = re.sub(r"^\[[✔ ]\]\s*", "", m.group(2).strip()).rstrip("✔").strip()
                    if label and not any(label.rstrip(".。 ").startswith(x) for x in _ASK_META_OPTS):
                        seen.append(label)
            hits = [i for i, c in enumerate(cache["qs"])
                    if c and seen and set(seen) <= {o["label"] for o in c["options"]}]
            if len(hits) != 1:
                return None
            tab = hits[0]
    checks, selected, cursor = _ask_pane_state(lines)
    headers = cache["headers"]
    questions = [dict({k: v for k, v in c.items() if k != "width"},
                      header=headers[i] if i < len(headers) else c.get("header", "")) if c
                 else {"q": "", "header": headers[i] if i < len(headers) else f"質問{i + 1}",
                       "multi": False, "options": []}
                 for i, c in enumerate(cache["qs"])]
    return {"role": "ask", "id": "pane:" + session, "questions": questions,
            "text": next((q["q"] for q in questions if q["q"]), ""), "at": "",
            "dialog": {"tab": tab, "checks": checks, "selected": selected,
                       "answered": cache.get("answered", [False] * len(questions)), "cursor": cursor}}


def _ask_pane_ask(session: str, mark=None, _widened: bool = False) -> dict | None:
    """ペインのダイアログ表示から合成した回答待ちask（dialog付き）を返す。
    タブバー（☐/☒）が無い画面＝AskUserQuestion以外の選択UI（permission等）はNone。
    非表示タブは見出ししか分からないため、タブを開くたびに表示内容を
    セッション別キャッシュへ蓄積し、既読タブの選択肢を保持する"""
    pane = run([TMUX, "capture-pane", "-p", "-t", _tgt(session)])
    lines = pane.splitlines()
    bar = -1
    for i, line in enumerate(lines):
        if "☐" in line or "☒" in line:
            bar = i
    if bar < 0:
        # 窓が低いと Claude Code はダイアログの上（タブの行）を描かず下だけを描く（ターミナルを
        # 使った後は、つないでいた端末の小さい窓の大きさのまま残る）。見えている問いの文が
        # 覚えている問いと合えば、覚えから組み立てる（iOS 条件 306・レビュー 101）
        ask = _ask_pane_from_cache(session, lines, mark)
        if ask is None and not _widened and not _ask_pane_cache.get(session) and \
                not run([TMUX, "list-clients", "-t", _tgt(session)]).strip():
            # 覚えが無い問いを初めて読むときに、タブの行が窓の外にある。どの端末もつないで
            # いなければ誰も見ていないので、窓を広げてから読み直す（iOS 条件 306・レビュー 102）。
            # resize-window は窓の window-size を manual に替えるので、すぐ外して既定に戻す。
            # 外さないと、あとで端末をつないでも 120×50 のまま描かれる（レビュー 103）
            run([TMUX, "resize-window", "-t", _tgt(session), "-x", "120", "-y", "50"])
            run([TMUX, "set-option", "-wu", "-t", _tgt(session), "window-size"])
            time.sleep(0.5)
            return _ask_pane_ask(session, mark, _widened=True)
        if ask is None:
            _ask_pane_forget(session, mark)
        return ask
    headers = [h.strip() for h in re.findall(r"[☐☒]\s*([^☐☒✔←→]+)", lines[bar])]
    answered = [c == "☒" for c in lines[bar] if c in "☐☒"]
    # 本文から質問文・選択肢・チェック状態を読む。
    # cur: None=質問文の収集中 / dict=直前の選択肢（折返し説明の連結先） /
    #      False=メタ選択肢・罫線以降の読み捨て中
    qlines: list[str] = []
    opts: list[dict] = []
    multi, selected, checks, cur = False, None, [], None
    cursor = None
    # previewを持つ質問は選択肢の右に枠付きで内容が並ぶ。枠はラベルでは
    # ないので落とす。中身は折り返しで切れており復元できないため、
    # 「preview形式である」ことだけをarrowとして伝える（数字キーが効かない）
    arrow = any(_BOX_RE.search(x) for x in lines[bar + 1:])
    # Type something の行は、文が入ると「Type something」の字が消えて選択肢と見分けがつかないので、番号で除く（iOS 条件 651）
    other_n = _ask_rows(lines[bar + 1:])["other"]
    for line in lines[bar + 1:]:
        line = _BOX_RE.sub("", line)
        t = line.strip()
        if not t:
            continue
        if t.startswith("─") or t.startswith("Enter to") or t.startswith("Notes:"):
            cur = False  # 罫線とキー操作のヒントは選択肢の説明ではない
            continue
        m = _ASK_OPT_RE.match(line)
        if m:
            if re.match(r"^\s*❯\s*[1-9]\.", line):
                cursor = int(m.group(1))
            label = m.group(2).strip()
            n = int(m.group(1))
            boxed = re.match(r"^\[([✔ ])\]\s*(.*)$", label)
            if boxed:  # 複数選択「2. [✔] 米」
                label = boxed.group(2)
            elif label.endswith("✔"):  # 単一選択の選択済み「1. 赤 ✔」
                label = label[:-1].strip()
            if n == other_n or any(label.rstrip(".。 ").startswith(x) for x in _ASK_META_OPTS):
                cur = False  # CCが付ける疑似選択肢（自由入力・チャット継続）は出さない
                continue
            if boxed:
                multi = True
                if boxed.group(1) == "✔":
                    checks.append(n)
            elif m.group(2).strip().endswith("✔"):
                selected = n
            cur = {"label": label, "desc": ""}
            opts.append(cur)
        elif isinstance(cur, dict):
            cur["desc"] = (cur["desc"] + " " + t).strip()
        elif cur is None:
            qlines.append(t)
    cache = _ask_pane_cache.get(session)
    # ペインが狭いとCCはタブの見出しを「果...」のように切る。幅が変わっただけで
    # 別のダイアログとみなすと既読タブの選択肢を失うため、切れた見出しは前方一致で
    # 同じとみなし、切れていない（長い）方を残す（iOS 条件 306・レビュー 98）
    if cache and mark is not None and cache.get("mark") != mark:
        cache = None  # 会話が先へ進んだ＝前のダイアログは閉じた
    if not cache or len(cache["headers"]) != len(headers) or \
            not all(_ask_header_same(a, b) for a, b in zip(cache["headers"], headers)):
        cache = {"headers": headers, "qs": [None] * len(answered), "mark": mark}
        _ask_pane_cache[session] = cache
    else:
        cache["headers"] = [_ask_header_fuller(a, b) for a, b in zip(cache["headers"], headers)]
    cache["answered"] = answered
    headers = cache["headers"]
    flatbody = re.sub(r"\s+", "", "\n".join(lines[bar + 1:]))
    esc = run([TMUX, "capture-pane", "-e", "-p", "-t", _tgt(session)]).splitlines()
    # 2回の取り込みの間に画面が動いたときは色を使わない（同じ行にタブが無い）
    colored = _ask_current_tab(esc[bar]) \
        if bar < len(esc) and ("☐" in esc[bar] or "☒" in esc[bar]) else None
    if _ask_review_flat(flatbody) or colored == "submit":
        tab = "submit"
    else:
        if not opts:
            return None  # 会話文中の☐等の誤検出（ダイアログ本文が無い）
        qtext = _join_wrapped(qlines)
        qflat = re.sub(r"\s+", "", qtext)[:40]
        tab = colored if isinstance(colored, int) and colored < len(cache["qs"]) else None
        if tab is None:
            tab = next((i for i, c in enumerate(cache["qs"])
                        if c and re.sub(r"\s+", "", c["q"])[:40] == qflat), None)
        if tab is None:
            # 初見の内容のタブ位置は画面から直接は分からないため推定する:
            # ダイアログは0番から始まり回答で前進するので「最初の未回答タブ」、
            # 全回答済み（回答済みタブへ戻った直後等）は最後のタブとみなす
            tab = next((i for i, a in enumerate(answered) if not a),
                       len(answered) - 1)
        # 狭いペインでは選択肢の折り返しで「Type something」が割れて余計な選択肢が
        # 増えるなど読み違えるので、前により広い幅で読んだ中身があれば上書きしない
        width = max((len(x) for x in lines[bar:]), default=0)
        prev = cache["qs"][tab]
        same = prev and re.sub(r"\s+", "", prev["q"])[:40] == qflat
        if not same or width >= prev.get("width", 0):
            cache["qs"][tab] = {
                "q": qtext, "header": headers[tab] if tab < len(headers) else "",
                "multi": multi, "arrow": arrow, "options": opts, "width": width}
    questions = [dict({k: v for k, v in c.items() if k != "width"},
                      header=headers[i] if i < len(headers) else c.get("header", "")) if c
                 else {"q": "", "header": headers[i] if i < len(headers) else f"質問{i + 1}",
                       "multi": False, "options": []}
                 for i, c in enumerate(cache["qs"])]
    if not questions:
        return None
    return {"role": "ask", "id": "pane:" + session, "questions": questions,
            "text": next((q["q"] for q in questions if q["q"]), ""), "at": "",
            "dialog": {"tab": tab, "checks": checks, "selected": selected,
                       "answered": answered, "cursor": cursor}}


# PreToolUse のフック hooks/ask-capture.py が、AskUserQuestion のダイアログが開く前に
# 中身（tool_input.questions）を ~/.claude/state/ask-pending/<セッション ID>.json に保存する
ASK_SAVED_DIR = HOME / ".claude" / "state" / "ask-pending"


def _ask_flat(t) -> str:
    return re.sub(r"\s+", "", t if isinstance(t, str) else "")


def _ask_add_saved(sid: str, ask: dict | None) -> dict | None:
    """画面から組んだ問いに、フックが保存した中身から選択肢の preview を足す。
    画面の preview は選択肢の右の枠に折り返して描かれ、切れていて読み戻せないので
    _ask_pane_ask は捨てている。
    問いは文の頭 40 字（空白を除く）で、選択肢は名前の頭（画面で … に切れた所まで）で合わせ、
    名前で合わないときは選択肢の数が同じなら同じ順番のものを使う。保存が無い・合わないときはそのまま返す"""
    if not ask or not SESSION_ID_RE.match(sid or ""):
        return ask
    try:
        saved = json.loads((ASK_SAVED_DIR / f"{sid}.json").read_text()).get("questions") or []
    except (OSError, ValueError, AttributeError):
        return ask
    saved = [q for q in saved if isinstance(q, dict)]
    changed = False
    out = []
    for q in ask.get("questions") or []:
        flat = _ask_flat(q.get("q"))[:40]
        m = next((s for s in saved if flat and _ask_flat(s.get("question"))[:40] == flat), None)
        if m is None or not q.get("options"):
            out.append(q)
            continue
        sopts = [o for o in (m.get("options") or []) if isinstance(o, dict)]
        opts = []
        for i, o in enumerate(q["options"]):
            lab = _ask_flat(o.get("label")).rstrip("…")
            so = next((x for x in sopts if lab and _ask_flat(x.get("label")).startswith(lab)), None)
            if so is None and len(sopts) == len(q["options"]):
                so = sopts[i]
            p = (so or {}).get("preview")
            if isinstance(p, str) and p.strip():
                opts.append({**o, "preview": p})
                changed = True
            else:
                opts.append(o)
        out.append({**q, "options": opts})
    return {**ask, "questions": out} if changed else ask


# ---- 質問の「Type something」（Other。自由入力の答え。iOS 条件 651・dist-api.md 3 章の ask-other）----
# Claude Code 2.1.336 で測った動き（2026-12-04、使い捨ての会話 3 本）:
# - 単一選択: 空の「N. Type something.」の行の数字でカーソルがその行に移り、打った文が入る。Enter で答えが決まり次の問いへ進む。
#   文がもうある行の数字は、前の文のまま答えが決まって直せない。なので行へは ↑↓ で移る
# - 複数選択: 数字はチェックの付け外しだけでカーソルは動かず、カーソルが別の行のときに打った文は消える（本人が答えられなかったわけ）。
#   行で打つとチェックが付き、Enter で外れる。↑ で離れると文とチェックが残り、その後の Tab で次の問いへ進む
#   （欄の中の Tab は、問いの中の「Next」「Submit」の行へ移るだけ）
# - preview の付いた問いには行が無い（「n to add notes」と番号の無い「Chat about this」だけ）
# - 改行は欄の中では改行になるが、Claude には落ちて届く。ctrl-u は折り返した最後の 1 行分しか消さない。ctrl-e と BSpace なら全部消える
ASK_OTHER_MAX = 500
_ASK_OTHER_LOCK = threading.Lock()
_ASK_MARK_RE = re.compile(r"^\[([✔ ])\]\s*(.*)$")


def _ask_rows(body: list[str]) -> dict:
    """質問のダイアログの本文の行から、番号の行（選択肢・Type something・Chat about this）を読む。
    返す: cursor（❯ の行の番号）・multi（複数選択か）・chat（Chat about this の番号）・other（Type something の行の番号。無ければ None）・
    other_text（その行に入っている文。空なら None）・other_on（単一選択の ✔ か複数選択の [✔]）"""
    rows, cursor, chat, cur = [], None, None, None
    for raw in body:
        line = _BOX_RE.sub("", raw)
        t = line.strip()
        if not t:
            continue
        m = _ASK_OPT_RE.match(line)
        if m:
            n = int(m.group(1))
            if n == 1:      # 番号が 1 から振り直されたら、前の並びは会話の中の番号の行
                rows, cursor, chat = [], None, None
            if re.match(r"^\s*❯\s*[1-9]\.", line):
                cursor = n
            cur = {"n": n, "label": m.group(2).strip(), "cont": []}
            rows.append(cur)
            if cur["label"].rstrip(".。 ").startswith("Chat about this"):
                chat, cur = n, None
            continue
        if t.startswith("─") or t.startswith("Enter to") or t.startswith("Notes:") or t.lstrip("❯").strip() in ("Next", "Submit"):
            cur = None      # 罫線・キーの案内・複数選択の問いの中の「Next」「Submit」の行で、行の続きが終わる
            continue
        if cur is not None:
            cur["cont"].append(t)
    multi = any(_ASK_MARK_RE.match(r["label"]) for r in rows)

    def bare(label: str) -> tuple[str, bool]:
        mm = _ASK_MARK_RE.match(label)
        if mm:
            return mm.group(2).strip(), mm.group(1) == "✔"
        if label.endswith("✔"):
            return label[:-1].rstrip(), True
        return label, False

    other = None
    if chat and chat > 2 and any(r["n"] == chat - 1 for r in rows):
        other = chat - 1    # Type something は Chat about this のすぐ上。文が入ると「Type something」の字は消える
    else:
        other = next((r["n"] for r in rows if bare(r["label"])[0].rstrip(".。 ") == "Type something"), None)
    text, on = None, False
    row = next((r for r in rows if r["n"] == other), None)
    if row:
        first, on = bare(row["label"])
        joined = _join_wrapped([first] + row["cont"])
        text = None if (not row["cont"] and first.rstrip(". ") == "Type something") or not joined else joined
    return {"cursor": cursor, "multi": multi, "chat": chat, "other": other, "other_text": text, "other_on": on}


def _ask_other_screen(session: str) -> dict:
    """自由入力の操作の前後に見る、いまのダイアログ。tab: 問いの番号・"submit"・None、answered: タブの行の ☒（見えなければ None）、
    ほかは _ask_rows の値。capture-pane は色つきの 1 回だけ（2 回取ると間に画面が動く）"""
    esc = run([TMUX, "capture-pane", "-p", "-e", "-t", _tgt(session)], quiet=True)
    esc_lines = esc.splitlines()
    lines = _SGR_RE.sub("", esc).splitlines()
    bar = max((i for i, ln in enumerate(lines) if "Submit" in ln and ("☐" in ln or "☒" in ln)), default=-1)
    if bar >= 0:
        body = lines[bar + 1:]
        tab = _ask_current_tab(esc_lines[bar]) if bar < len(esc_lines) else None
        if _ask_review_flat(re.sub(r"\s+", "", "".join(body))):
            tab = "submit"
        answered = [c == "☒" for c in lines[bar] if c in "☐☒"]
    else:
        # 窓が低くタブの行が見えないとき（iOS 条件 306）は、覚えている問いの文から今の問いを決める
        body = lines[-60:]
        if _ask_review_bottom(lines):
            tab = "submit"
        else:
            ask = _ask_pane_from_cache(session, lines)
            tab = (ask or {}).get("dialog", {}).get("tab")
        answered = None
    return {"tab": tab, "answered": answered, **_ask_rows(body)}


def _ask_other_wait(session: str, done, secs: float) -> dict:
    """画面を 0.15 秒ごとに読み直し、done(画面) が真になるか secs 秒たったら、最後に読んだ画面を返す。
    質問が閉じたら tab を None にして返す"""
    end = time.monotonic() + secs
    while True:
        time.sleep(0.15)
        st = _ask_other_screen(session) if _ask_dialog_open(session) else \
            {"tab": None, "cursor": None, "other_text": None, "other_on": False, "multi": False, "other": None}
        if done(st) or time.monotonic() >= end:
            return st


def _ask_other_clean(text: str) -> str:
    """改行・タブは空白に替え（Claude Code は欄の改行を落として渡す）、ほかの制御文字を除いて前後を詰める"""
    t = re.sub(r"\r\n|[\r\n\t]", " ", text or "")
    return re.sub(r"[\x00-\x1f\x7f]", "", t).strip()


def _ask_other_attach(session: str, ask: dict | None) -> dict | None:
    """アプリに返す問いに、自由入力の答えの値を足す（iOS 条件 651）。
    questions[i].other: その問いに Type something の行があるか（preview の付いた問いは無い）。
    questions[i].other_text・other_on: 今のタブの問いだけ、その行に入っている文と、選ばれているか（ほかの問いは null と false）。
    dialog の checks・selected からは Type something の行の番号を除く（選ばれているかは other_on で見る）"""
    if not ask or not ask.get("questions"):
        return ask
    dialog = dict(ask.get("dialog") or {})
    tab = dialog.get("tab")
    scr = None
    if isinstance(tab, int):
        try:
            scr = _ask_other_screen(session)
        except Exception:
            scr = None
        if scr and scr["tab"] != tab:
            scr = None      # 読み直す間に画面が動いた
    out = []
    for i, q in enumerate(ask["questions"]):
        has = not (q.get("arrow") or any((o.get("preview") or "").strip() for o in q.get("options") or []))
        q = {**q, "other": has, "other_text": None, "other_on": False}
        if scr and i == tab:
            q.update(other=scr["other"] is not None, other_text=scr["other_text"], other_on=scr["other_on"])
            n = scr["other"]
            if n is not None:
                dialog["checks"] = [c for c in dialog.get("checks") or [] if c != n]
                if dialog.get("selected") == n:
                    dialog["selected"] = None
        out.append(q)
    res = {**ask, "questions": out}
    if ask.get("dialog") is not None:
        res["dialog"] = dialog
    return res


class AskOther(BaseModel):
    session: str
    q: int          # 問いの番号（0 始まり）。アプリは先に tab・btab でこの問いへ移ってから呼ぶ
    text: str


@app.post("/api/term/ask-other")
def term_ask_other(req: AskOther):
    """質問の問い q の「Type something」の行に文を入れて答える（iOS 条件 651・dist-api.md 3 章）。
    ↑↓ でその行へ移り、前の文があれば消し、打つ。単一選択は Enter で答えを決め（次の問いか送信の画面へ進む）、
    複数選択は ↑ で欄を出る（文とチェックが残り、アプリの tab・回答を送信が今までどおり効く）。送った後に画面を読み直して確かめる"""
    if not SESSION_RE.match(req.session):
        raise HTTPException(400, "不正なセッション名")
    text = _ask_other_clean(req.text)
    if not text:
        raise HTTPException(400, "文を入れてください")
    if len(text) > ASK_OTHER_MAX:
        raise HTTPException(400, f"{ASK_OTHER_MAX} 字までにしてください")
    tgt = _tgt(req.session)

    def refuse(why: str, detail: str):
        _key_debug(req.session, f"ask-other-refused:{why}:q{req.q}")
        raise HTTPException(409, detail)

    with _ASK_OTHER_LOCK:
        if not _ask_dialog_open(req.session):
            refuse("closed", "質問はもう閉じていました")
        st = _ask_other_screen(req.session)
        _key_debug(req.session, f"ask-other:q{req.q}:len{len(text)}@{st['tab']}")
        if st["tab"] != req.q:
            refuse("tab", "質問の画面が変わっていました。もう一度選んでください")
        n = st["other"]
        if n is None:
            refuse("none", "この質問は自由入力で答えられません")
        c = st["cursor"] or 1
        for _ in range(9):              # 行へは ↑↓ で 1 つずつ移る（数字は単一選択で前の文のまま答えを決め、複数選択では移らない）
            if c == n:
                break
            run([TMUX, "send-keys", "-t", tgt, "Down" if c < n else "Up"])
            time.sleep(0.12)
            c += 1 if c < n else -1
        st2 = _ask_other_wait(req.session, lambda s: s["cursor"] == n or s["tab"] != req.q, 3)
        if st2["tab"] != req.q or st2["cursor"] != n:
            refuse("move", "質問の画面が変わっていました。もう一度選んでください")
        if st2["other_text"]:
            # 長い文は Claude Code が 1 字ずつ描き直すので、消し終わるまで数秒かかる（300 字で約 1 秒）
            run([TMUX, "send-keys", "-t", tgt, "C-e"])
            run([TMUX, "send-keys", "-t", tgt, "-N", str(min(len(st2["other_text"]) + 20, 4100)), "BSpace"])
            if _ask_other_wait(req.session, lambda s: not s["other_text"], 8)["other_text"]:
                refuse("clear", "前に入れた文を消せませんでした。もう一度送ってください")
        run([TMUX, "send-keys", "-t", tgt, "-l", "--", text])
        want = _ask_flat(text)
        typed = _ask_other_wait(req.session, lambda s: want[-20:] in _ask_flat(s["other_text"] or ""), 6)
        if want[-20:] not in _ask_flat(typed["other_text"] or ""):
            refuse("type", "自由入力の答えが入りませんでした。質問の画面を確認してください")
        if st2["multi"]:
            run([TMUX, "send-keys", "-t", tgt, "Up"])     # 欄を出る。Enter はチェックを外す
            after = _ask_other_wait(req.session, lambda s: s["cursor"] != n, 3)
            ok = after["tab"] == req.q and after["cursor"] != n and after["other_on"] and \
                want[:20] in _ask_flat(after["other_text"] or "")
        else:
            run([TMUX, "send-keys", "-t", tgt, "Enter"])
            # 答えが決まると次の問いか送信の画面へ進む。問いが 1 つなら質問が閉じる
            after = _ask_other_wait(req.session, lambda s: s["tab"] != req.q, 4)
            ok = after["tab"] != req.q
        if not ok:
            refuse("verify", "自由入力の答えが入りませんでした。質問の画面を確認してください")
        return {"ok": True, "tab": after["tab"], "ts": time.time()}


CLAUDE_LOG_WAIT_MAX = 8.0     # 変化待ちの上限秒。VIEWING_SECS より短くして視聴中判定を切らさない
CLAUDE_LOG_PROBE_SEC = 0.2    # 変化の見張り間隔


def _claude_log_probe(session: str, info: dict):
    """会話画面に出る内容が変わったかを安く見張るための指標。会話ログ（JSONL）の大きさと
    更新時刻、tmux 画面の中身（スピナー・ダイアログ・経過秒はここに出る）"""
    st = None
    if info.get("jsonl"):
        try:
            x = Path(info["jsonl"]).stat()
            st = (x.st_size, x.st_mtime_ns)
        except OSError:
            st = None
    return (st, hash(run([TMUX, "capture-pane", "-p", "-t", _tgt(session)], quiet=True)), _parked_probe(session),
            CARDS.rev(session))


def _wait_claude_log_change(session: str, info: dict, wait: float) -> None:
    """会話に動きが出るまで最大 wait 秒待つ（ロングポーリング）。画面を開いている間の
    ポーリングを「変化があれば即、無ければ小さな空振り」にして、更新を速くしつつ回線を使わない"""
    base = _claude_log_probe(session, info)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        time.sleep(CLAUDE_LOG_PROBE_SEC)
        if info.get("jsonl") is None:
            return      # 起動直後はログが現れるのを長く待たず、通常の取得に任せる
        if _claude_log_probe(session, info) != base:
            return


@app.get("/api/term/claude-log")
def term_claude_log(session: str, limit: int = 80, wait: float = 0, sig: str = "", events: int = 0):
    """会話画面の中身。wait>0 かつ前回の sig を添えると、変化が出るまで（最大 wait 秒）
    待ってから返し、中身が前回と同じなら {"unchanged": true} だけを返す"""
    if not SESSION_RE.match(session):
        raise HTTPException(400, "不正なセッション名")
    limit = max(20, min(limit, 3000))
    info = next((s for s in _term_claude_sessions() if s["name"] == session), None)
    if info is None:
        raise HTTPException(404, "このセッションでClaudeが起動していません")
    _last_view[session] = time.time()
    with _JSON_LOCK:   # 会話のログを読んだら未読から外す（アイコンの数字。iOS の合格条件 331）
        cleared = unread_mod.mark_viewed(UNREAD_FILE, session)
    if cleared:   # 未読が減ったら、アイコンの数字だけを付け直す通知を送る（アプリの取り直しに頼らない）
        threading.Thread(target=_apns_badge_sync, daemon=True).start()
    if wait > 0 and sig:
        _wait_claude_log_change(session, info, min(float(wait), CLAUDE_LOG_WAIT_MAX))
        info = next((s for s in _term_claude_sessions() if s["name"] == session), None)
        if info is None:
            raise HTTPException(404, "このセッションでClaudeが起動していません")
    resp = _build_claude_log(session, limit, info, events=bool(events))
    resp["progress"] = _progress_for(session)   # 作業の見通し（無ければ null）
    resp["cards"] = CARDS.get(session)["cards"]   # 使う人のカード（dist-api.md 7 章。無ければ []）
    import hashlib
    cur = hashlib.sha1(json.dumps(resp, sort_keys=True, default=str,
                                  ensure_ascii=False).encode()).hexdigest()[:16]
    if sig and sig == cur:
        return {"unchanged": True, "sig": cur}
    resp["sig"] = cur
    return resp


def _build_claude_log(session: str, limit: int, info: dict, events: bool = False) -> dict:
    if info.get("provider") == "codex":
        msgs, model, ctx, capacity = codex_sessions.parse(info["jsonl"], limit)
        import html
        msgs = [{**m, "html": markdown.markdown(html.escape(m["text"]), extensions=["fenced_code", "tables"])}
                if m["role"] == "claude" else m for m in msgs]
        import time
        _last_view[session] = time.time()
        return {"project": session, "title": info["title"], "provider": "codex", "model": model,
                "status": info["status"], "messages": msgs, "context_tokens": ctx, "context_window": capacity,
                "cost_usd": 0, "current_tool": None, "activity": [], "agents": [], "teammates": [],
                "question": None, "screen": info.get("dialog"), "limit": None,
                "spinner": info.get("spinner", ""), "term": True,
                "more": bool(info["jsonl"] and (len(msgs) >= limit or Path(info["jsonl"]).stat().st_size > max(400_000, limit * 5000)))}
    if info["jsonl"] is None:
        # 起動直後（最初のメッセージ前）はまだ会話ログが無い。
        # セットアップ系ダイアログで止まっていれば画面テキストを渡す
        import time
        _last_view[session] = time.time()
        banner = _pane_banner(session)
        return {"project": session, "title": info["title"], "model": "",
                "banner": banner, "effort": _default_effort("", banner),
                "status": info["status"], "messages": [], "context_tokens": 0,
                "cost_usd": 0, "current_tool": None, "activity": [],
                "agents": [], "teammates": [], "limit": None,
                "screen": info.get("dialog"), "login": info.get("login"),
                "term": True, "more": False}
    fp = Path(info["jsonl"])
    (msgs, activity, model, ctx, current, pending_ask), more = _parse_session_tail(fp, limit, events=events)
    msgs = msgs[-limit:]
    msgs = [{**m, "html": markdown.markdown(
                 m["text"], extensions=["tables", "fenced_code", "nl2br"])}
            if m["role"] == "claude" else m for m in msgs]
    import time
    _last_view[session] = time.time()  # 視聴中は通知を抑止するための記録
    # 画面検出（choice）とJSONL検出（pending_ask）のどちらかが選択待ちを示せば明示する
    status = info["status"]
    if status != "running" and pending_ask:
        status = "choice"
    login = info.get("login")
    if login and login["stage"] != "needed":
        pending_ask = None  # /login画面は専用カードで扱う（画面合成の選択UIは出さない）
        _ask_pane_cache.pop(session, None)
    elif pending_ask:
        # メッセージ配列側のオブジェクトを汚さないようコピーに画面状態を載せる
        pending_ask = {**pending_ask,
                       "dialog": _ask_dialog_state(session, pending_ask["questions"])}
        _ask_pane_cache.pop(session, None)
    elif status == "choice":
        # ダイアログ表示中はtool_useがまだJSONLに無い（回答確定まで書かれない）
        # ため、ペイン表示から質問を合成して回答UIを出す
        pending_ask = _ask_add_saved(fp.stem, _ask_pane_ask(session, _ask_pane_mark(msgs)))
        if pending_ask:
            msgs.append({k: v for k, v in pending_ask.items() if k != "dialog"})
    else:
        _ask_pane_forget(session, _ask_pane_mark(msgs))
    pending_ask = _ask_other_attach(session, pending_ask)
    # 番号付きだがAskUserQuestion形式でない選択UI（permission確認・/theme等）は
    # 質問に構造化できないので、番号なしダイアログと同じ画面カードで操作させる。
    # /themeのようにカーソル位置で番号付き検知（❯ 1.）に出入りする画面でも、
    # カードが出たり消えたりしないようにする
    screen = info.get("dialog")
    if status == "choice" and not pending_ask and not screen and \
            not (login and login["stage"] != "needed"):
        screen = _pane_dialog(run([TMUX, "capture-pane", "-p", "-t", _tgt(session)]))
    # 名前を付けて召喚したチームメイトは自分のJSONLを持つ独立したエージェントで、
    # このセッションのログには現れない。一覧から会話を読めるよう会話のポーリングに
    # 相乗りさせる（走査は mtime 窓とキャッシュで抑えてある）
    try:
        mates = [a for a in _team_subagents() if a["session"] == session]
    except OSError:
        mates = []      # 走査に失敗しても会話の表示は続ける
    # 起動の案内は会話の先頭が読めている間だけ要る（アプリは more が偽のときだけ描く）。その間は毎回画面を読み直し、絵が替われば
    # 新しい絵を返す（アニメーションに付いていく。合格条件 323）。先頭が外れた後は最後に読めた値
    banner = _pane_banner(session) if not more else _BANNERS.get(session)
    return {"project": session, "title": info["title"], "model": model, "effort": _session_effort(fp), "banner": banner,
            "status": status, "messages": msgs, "context_tokens": ctx,
            "question": pending_ask,
            # 選択ダイアログの画面テキスト。フロントはこれがあれば
            # 「画面文字列＋キー操作」のカードを出す
            "screen": screen or None,
            "login": login,
            "limit": info.get("limit"),
            "cost_usd": _session_cost(fp), "current_tool": current,
            "spinner": info.get("spinner", ""),
            # 今の実行の開始時刻（epoch秒）。エコーの並べ分けに使う
            "running_since": _running_since.get(session),
            "activity": activity[-30:], "agents": _session_agents(fp),
            # 会話を裏の作業（Claude Code の job）に移したときの、その作業の名前と状態（移していなければ null。合格条件 324）
            "job": _parked_job_info(session),
            "teammates": mates, "term": True, "more": more}


# ---------- ファイル添付（tmuxビューの送信でパスを添える） ----------

UPLOADS = BASE / "uploads"
UPLOAD_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".svg"}
# claude.aiの添付が受け付ける文書・コード形式に合わせる（+.stl等の独自分）
UPLOAD_EXTS = UPLOAD_IMAGE_EXTS | {
    ".pdf", ".txt", ".md", ".csv", ".json", ".log", ".yml", ".yaml",
    ".html", ".htm", ".sql", ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt",
    ".odt", ".rtf", ".epub", ".tex", ".ipynb", ".xml", ".toml", ".ini",
    ".py", ".js", ".jsx", ".ts", ".tsx", ".sh", ".bash", ".zsh",
    ".c", ".cpp", ".h", ".hpp", ".cs", ".java", ".go", ".rb", ".php",
    ".swift", ".kt", ".rs", ".scala", ".css", ".scss",
    ".stl",
    # 書庫（Xのデータアーカイブ等。展開はClaude側で行う）
    ".zip", ".tar", ".gz", ".tgz", ".7z"}
UPLOAD_RE = re.compile(r"^[a-f0-9]{12}\.[a-z0-9]+$")
UPLOAD_MAX_RAW = 2 * 1024 * 1024 * 1024  # 生ボディ送信の上限（2GB）。書庫は数百MBになる


@app.on_event("startup")
def start_upload_pruning():
    # 添付は 90 日より古い物と、合計 2GB を超えた分の古い順に消す（7 日以内の物は残す。rc_log.prune_uploads。
    # 2026-12-04 開発に使っている Mac の uploads が 593 件・918MB になり、消す処理が無かった）
    rc_log.start_upload_pruning(UPLOADS)


class Upload(BaseModel):
    name: str
    data_b64: str


@app.post("/api/claude/upload")
def claude_upload(req: Upload):
    import base64
    ext = Path(req.name).suffix.lower()
    if ext not in UPLOAD_EXTS:
        raise HTTPException(400, f"対応していないファイル形式です（{ext}）")
    try:
        data = base64.b64decode(req.data_b64)
    except Exception:
        raise HTTPException(400, "不正なデータ")
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(400, "15MBを超えています")
    UPLOADS.mkdir(exist_ok=True)
    fname = uuid.uuid4().hex[:12] + ext
    (UPLOADS / fname).write_bytes(data)
    return {"file": fname, "path": str(UPLOADS / fname)}


@app.post("/api/claude/upload/raw")
async def claude_upload_raw(request: Request, name: str):
    """ファイル本体をそのままPOSTする版（base64を経由しないので大きなファイル向け）。
    フロントは fetch(..., {body: file}) で送る。ストリームで書き込み、上限超過で中断する"""
    ext = Path(name).suffix.lower()
    if ext not in UPLOAD_EXTS:
        raise HTTPException(400, f"対応していないファイル形式です（{ext}）")
    UPLOADS.mkdir(exist_ok=True)
    fname = uuid.uuid4().hex[:12] + ext
    dest = UPLOADS / fname
    size = 0
    with open(dest, "wb") as f:
        async for chunk in request.stream():
            size += len(chunk)
            if size > UPLOAD_MAX_RAW:
                f.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(400, "2GBを超えています")
            f.write(chunk)
    if size == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "空のファイルです")
    return {"file": fname, "path": str(dest), "size": size}


# 利用者が持ち込んだファイル（添付・会話に出たファイル・プレビュー）の HTML・SVG は、CSP の sandbox でオリジンを切り離して返す。
# スクリプトは動くが、API と同じオリジンにならないので、ブラウザ・アプリの WebView に付いた cookie で /api/term/send などを呼べない
# （2026-12-05 提出前レビュー: 外から取ってきた HTML を会話に出して開くと、中のスクリプトが Mac でコマンドを動かせた）。
# 画像・PDF などに sandbox を付けると WebKit が表示しないことがあるので、ほかの種類は nosniff だけ
USER_DOC_SUFFIXES = {".html", ".htm", ".xhtml", ".svg", ".svgz", ".xml"}
USER_DOC_CSP = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox allow-forms allow-modals allow-downloads"


def _user_file_headers(p: Path) -> dict:
    h = {"X-Content-Type-Options": "nosniff"}
    if p.suffix.lower() in USER_DOC_SUFFIXES:
        h["Content-Security-Policy"] = USER_DOC_CSP
    return h


def _user_file_response(p: Path, dl: int = 0, filename: str | None = None) -> FileResponse:
    """利用者が持ち込んだファイルを返す。dl なら保存させる（Content-Disposition: attachment）"""
    return FileResponse(p, filename=filename or p.name, headers=_user_file_headers(p)) if dl \
        else FileResponse(p, headers=_user_file_headers(p))


@app.get("/api/claude/upload/{fname}")
def claude_upload_get(fname: str, dl: int = 0):
    if not UPLOAD_RE.match(fname) or not (UPLOADS / fname).exists():
        raise HTTPException(404, "not found")
    p = UPLOADS / fname
    return _user_file_response(p, dl, fname)


# ---------- 会話中に提示されたファイルの配信 ----------
# 会話ログ（JSONL）に実際に登場するパス文字列に限って配信する（任意パス読み出しの防止）。
# ドット始まりの構成要素を含むパス（~/.ssh等の秘密情報）は対象外


def _find_session_jsonl(session: str, id: str, dir: str, agent: str) -> Path:
    if session:
        if not SESSION_RE.match(session):
            raise HTTPException(400, "不正なセッション名")
        info = next((s for s in _term_claude_sessions() if s["name"] == session), None)
        if info is None or not info.get("jsonl"):
            raise HTTPException(404, "セッションが見つかりません")
        fp = Path(info["jsonl"])
    elif id and dir:
        if not SESSION_ID_RE.match(id):
            raise HTTPException(400, "不正なセッション指定")
        fp = CLAUDE_PROJECTS / _dir_slug(_dir_from_ref(dir, must_exist=False)) / f"{id}.jsonl"
    else:
        raise HTTPException(400, "sessionまたはid+dirを指定してください")
    if agent:
        if not re.match(r"^[0-9a-f]{4,40}$", agent):
            raise HTTPException(400, "不正なエージェントID")
        fp = fp.parent / fp.stem / "subagents" / f"agent-{agent}.jsonl"
    if not fp.exists():
        raise HTTPException(404, "セッションログが見つかりません")
    return fp


# ---------- セッションが作った制作物（広い画面の右の列に並べる） ----------
ARTIFACT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
ARTIFACT_KINDS = {".html": "html", ".htm": "html", ".pdf": "pdf", ".svg": "image",
                  ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image", ".webp": "image",
                  ".md": "text", ".txt": "text", ".csv": "text", ".json": "text"}
# Bash の `cat > path <<EOF` / `tee path` で書いたファイルも拾う（ヒアドキュメントで作ることが多い）
ARTIFACT_SHELL_RE = re.compile(r"(?:>>?|\btee(?:\s+-a)?)\s*[\"']?([~/\w][^\s\"'<>|;&()]*\.(?:html?|md|pdf|png|svg|csv|json|txt|stl))\b")
ARTIFACT_CD_RE = re.compile(r"^\s*cd\s+([^\s;&|]+)\s*&&")
_artifact_cache: dict[str, tuple] = {}   # JSONLパス -> (size, mtime_ns, {パス: 最終時刻})


def _session_artifacts(jsonl: Path) -> dict[str, str]:
    """会話ログから、このセッションが書いたファイルのパスと最後に書いた時刻を集める。
    ログが変わっていなければ前回の結果を返す（10秒ごとに呼ばれるため）"""
    st = jsonl.stat()
    hit = _artifact_cache.get(str(jsonl))
    if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
        return hit[2]
    found: dict[str, str] = {}
    tail = 16 * 1024 * 1024
    with open(jsonl, "rb") as f:
        if st.st_size > tail:
            f.seek(st.st_size - tail)
            f.readline()     # 途中の行は捨てる
        for raw in f:
            if b'"tool_use"' not in raw:
                continue
            try:
                d = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if d.get("type") != "assistant":     # api-request-blob 等の複製は見ない
                continue
            content = (d.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            at = d.get("timestamp", "")
            cwd = d.get("cwd") or str(HOME)
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "tool_use":
                    continue
                inp = item.get("input") or {}
                name = item.get("name", "")
                if name in ARTIFACT_TOOLS:
                    fp = inp.get("file_path") or inp.get("notebook_path")
                    if isinstance(fp, str) and fp:
                        found[fp] = at
                elif name == "Bash" and isinstance(inp.get("command"), str):
                    cmd = inp["command"]
                    # 相対パスは、そのコマンドの cd 先（先頭の `cd X &&`）か実行時のcwdから解決する
                    mcd = ARTIFACT_CD_RE.match(cmd)
                    base = os.path.expanduser(mcd.group(1)) if mcd else cwd
                    for m in ARTIFACT_SHELL_RE.finditer(cmd):
                        fp = m.group(1)
                        if not fp.startswith(("/", "~")):
                            fp = os.path.normpath(os.path.join(base, fp))
                        found[fp] = at
    if len(_artifact_cache) >= 16:
        _artifact_cache.clear()
    _artifact_cache[str(jsonl)] = (st.st_size, st.st_mtime_ns, found)
    return found


@app.get("/api/term/claude-artifacts")
def term_claude_artifacts(session: str, limit: int = 60):
    """開いているセッションが作った（書いた）ファイルの一覧。新しい順。
    会話に出たパスだけなので、そのまま /api/session/file で開ける"""
    jsonl = _find_session_jsonl(session, "", "", "")
    items = []
    for path, at in _session_artifacts(jsonl).items():
        p = Path(os.path.expanduser(path))
        if any(part.startswith(".") for part in (*Path(path).parts, *p.parts)):
            continue
        try:
            st = p.stat()
        except OSError:
            continue       # 消したファイル・一時ファイルは出さない
        if not p.is_file():
            continue
        items.append({"path": path, "name": p.name, "kind": ARTIFACT_KINDS.get(p.suffix.lower(), "other"),
                      "at": at, "size": st.st_size,
                      "mtime": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                      "dir": str(p.parent).replace(str(HOME), "~")})
    items.sort(key=lambda x: x["at"], reverse=True)
    return {"artifacts": items[:max(1, min(limit, 300))]}


@app.get("/api/session/file")
def session_file(path: str, session: str = "", id: str = "", dir: str = "",
                 agent: str = "", dl: int = 0):
    """会話中に提示されたファイルを開く。クライアントは本文中のパス文字列を
    そのまま渡し、サーバーはそれが該当セッションのJSONLに登場することを
    配信条件にする（会話に出ていないファイルは触らせない）"""
    jsonl = _find_session_jsonl(session, id, dir, agent)
    size = jsonl.stat().st_size
    tail = 16 * 1024 * 1024  # 長大セッションは末尾のみ照合（表示されるのも末尾側）
    with open(jsonl, "rb") as f:
        if size > tail:
            f.seek(size - tail)
        data = f.read().decode("utf-8", "replace")
    # パスには通常 " や \ が含まれないため、JSONエスケープを気にせず素の包含で判定できる
    if path not in data:
        raise HTTPException(403, "このセッションで提示されていないパスです")
    p = Path(os.path.expanduser(path)).resolve()
    if any(part.startswith(".") for part in (*Path(path).parts, *p.parts)):
        raise HTTPException(403, "隠しファイルは開けません")
    if not p.is_file():
        raise HTTPException(404, "ファイルがありません")
    if p.stat().st_size > 20 * 1024 * 1024:
        raise HTTPException(400, "20MBを超えるファイルは開けません")
    # dl=1: Content-Disposition: attachment を付けて端末への保存にする
    return _user_file_response(p, dl)


@app.get("/api/agents/usage")
def agents_usage():
    d = ai_usage.read_usage(HOME)
    if not _codex_available():
        d["providers"] = [p for p in d.get("providers", []) if p.get("provider") != "Codex"]
    return d


@app.get("/api/claude/usage")
def claude_usage():
    # 使用量キャッシュ（statusline等が書く非公開API oauth/usage の結果）があれば共有。
    # 無い環境でも空で返す（表示が消えるだけ）
    cache = HOME / ".claude" / ".usage-cache.json"
    if not cache.exists():
        return {"limits": []}
    try:
        d = json.loads(cache.read_text())
    except (OSError, ValueError):
        return {"limits": []}
    if not isinstance(d, dict):
        return {"limits": []}
    limits = []
    for lim in d.get("limits") or []:
        if not isinstance(lim, dict):
            continue
        label = {"session": "5h", "weekly_all": "週"}.get(lim.get("kind"))
        if lim.get("kind") == "weekly_scoped":
            label = ((lim.get("scope") or {}).get("model") or {}).get("display_name", "") + "週"
        if label:
            limits.append({"label": label, "percent": lim.get("percent"),
                           "resets_at": lim.get("resets_at")})
    # 上限のリセット（Claude の「設定 → 使用量」の「Limit resets」。2026-11-21）。claude.ai の画面が読む使用量の口では
    # cedar_ember.grants に残りの回数と期限が入る。oauth/usage の応答は同じ項目が null（2026-11-21 に見た）なので、今は空で返る。
    # 入るようになったら、そのまま iOS アプリのホームに出る
    resets = []
    ce = d.get("cedar_ember")
    grants = ce.get("grants") if isinstance(ce, dict) else None
    for g in grants if isinstance(grants, list) else []:   # 形が違うときは空（使用量のゲージまで巻き込まない。レビュー 190 の気づき 1）
        if isinstance(g, dict) and type(g.get("resets_left")) is int and g["resets_left"] > 0:   # 真偽値は数えない
            resets.append({"label": str(g.get("label") or ""), "left": g["resets_left"],
                           "ends_at": g.get("ends_at") if isinstance(g.get("ends_at"), str) else None})
    return {"limits": limits, "resets": resets,
            "cached_at": datetime.datetime.fromtimestamp(cache.stat().st_mtime)
            .strftime("%H:%M")}


# ---------- プレビュー（HTML資料の発行・閲覧） ----------
# Claudeが作ったHTMLを「発行」し、/preview/<id> でTailnet内のブラウザから
# 読めるようにする。発行はスナップショットのコピー（元ファイルが消えても残る）。
# 明示的に削除するまで保持し、同じ元ファイルの再発行は同じIDを上書きする

PREVIEWS_DIR = BASE / "previews"
PREVIEWS_META = PREVIEWS_DIR / "meta.json"
PREVIEW_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def _load_previews() -> dict:
    try:
        return json.loads(PREVIEWS_META.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_previews(meta: dict):
    PREVIEWS_DIR.mkdir(exist_ok=True)
    _write_json(PREVIEWS_META, meta)


def _preview_roots() -> list[Path]:
    # 発行を許すのは、アクセス許可済みディレクトリ（config.jsonのdirs）と
    # Claudeのscratchpad（/tmp配下）・このアプリのアップロード置き場だけ
    roots = [Path(os.path.expanduser(v)).resolve() for v in DIRS.values()]
    # Claude の履歴のフォルダ（iOS が履歴のフォルダで始める。条件 355）。ホーム自身は入れない（入れるとホームの下の
    # ~/Library・~/Downloads の HTML まで発行できる。レビュー 145 の申告外 1）
    home = HOME.resolve()
    roots += [p for p, _mt, _pdir in _history_folders() if p != home]
    roots += [Path("/private/tmp"), BASE / "uploads"]
    return roots


class PreviewPublish(BaseModel):
    path: str
    title: str | None = None


@app.post("/api/preview/publish")
@_serialized
def preview_publish(req: PreviewPublish):
    p = Path(os.path.expanduser(req.path)).resolve()
    if p.suffix.lower() not in (".html", ".htm"):
        raise HTTPException(400, "HTMLファイルのみ発行できます")
    if not p.is_file():
        raise HTTPException(404, "ファイルがありません")
    if not any(p.is_relative_to(r) for r in _preview_roots()):
        raise HTTPException(403, "アクセス許可されていない場所のファイルです")
    if any(part.startswith(".") for part in p.parts[1:]):
        raise HTTPException(403, "隠しディレクトリのファイルは発行できません")
    if p.stat().st_size > 20 * 1024 * 1024:
        raise HTTPException(400, "20MBを超えるファイルは発行できません")
    text = p.read_text(errors="replace")
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    title = (req.title or (m.group(1).strip() if m else "") or p.stem)[:120]
    meta = _load_previews()
    pid = next((k for k, v in meta.items() if v.get("src") == str(p)), None)
    if pid is None:
        stem = re.sub(r"[^A-Za-z0-9_-]", "-", p.stem)[:40].strip("-") or "page"
        pid = f"{stem}-{uuid.uuid4().hex[:6]}"
    PREVIEWS_DIR.mkdir(exist_ok=True)
    shutil.copyfile(p, PREVIEWS_DIR / f"{pid}.html")
    meta[pid] = {"src": str(p), "name": p.name, "title": title,
                 "at": datetime.datetime.now().isoformat(timespec="seconds")}
    _save_previews(meta)
    return {"id": pid, "url": f"/preview/{pid}", "title": title}


# セッションが別のWebサーバー（tailscale serveで公開したフォルダ等）に置いた資料も
# 一覧に並べる。config.json の shared_dirs: [{"dir": "~/…/share", "url": "/share/"}]。
# 読むのは直下のHTML・PDFと、index.htmlを持つフォルダだけ（中身は配信元が返す）
SHARED_EXTS = (".html", ".htm", ".pdf")


def _html_title(p: Path) -> str:
    try:
        with p.open(errors="replace") as f:
            m = re.search(r"<title[^>]*>(.*?)</title>", f.read(8192), re.S | re.I)
        return htmllib.unescape(m.group(1).strip())[:120] if m else ""
    except OSError:
        return ""


def _shared_items() -> list[dict]:
    items = []
    sds = list(CONFIG.get("shared_dirs") or [])
    pc = _pages_conf()
    if pc["serve"] and pc["dir"] and not any((sd.get("url") or "").rstrip("/") == "/share" for sd in sds):
        sds.append({"dir": str(pc["dir"]), "url": "/share/", "served": True})   # 配るサーバがアプリで選んだ資料のフォルダ（7-4）
    for i, sd in enumerate(sds):
        root = Path(os.path.expanduser(sd.get("dir", ""))).resolve()
        base = (sd.get("url") or "").rstrip("/") + "/"
        if not root.is_dir() or not base.startswith("/"):
            continue
        for e in root.iterdir():
            if e.name.startswith("."):
                continue
            if e.is_dir():
                page, url = e / "index.html", base + urllib.parse.quote(e.name) + "/"
                if not page.is_file():
                    continue
            elif e.suffix.lower() in SHARED_EXTS:
                page, url = e, base + urllib.parse.quote(e.name)
            else:
                continue
            if sd.get("served") and pages_mod.resolve(root, e.name) is None:
                continue   # このサーバが返さない物（フォルダの外を指す別名など）は並べない
            title = _html_title(page) if page.suffix.lower() != ".pdf" else ""
            at = datetime.datetime.fromtimestamp(page.stat().st_mtime)
            items.append({"id": f"s{i}-{uuid.uuid5(uuid.NAMESPACE_URL, url).hex[:12]}", "name": e.name, "title": title or e.name,
                          "at": at.isoformat(timespec="seconds"), "url": url,
                          "shared": True, "pdf": page.suffix.lower() == ".pdf"})
    return items


@app.get("/api/preview/list")
def preview_list():
    meta = _load_previews()
    items = [{"id": k, **v, "url": f"/preview/{k}"} for k, v in meta.items()]
    items += _shared_items()
    archived = set(_load_archived())
    for it in items:
        it["archived"] = it["id"] in archived
    items.sort(key=lambda x: x.get("at", ""), reverse=True)
    return {"previews": items}


# アーカイブは一覧から外すだけ（ファイルは動かさない。公開URLを貼った先が切れないように）
PREVIEWS_ARCHIVED = PREVIEWS_DIR / "archived.json"


def _load_archived() -> list[str]:
    try:
        return json.loads(PREVIEWS_ARCHIVED.read_text())
    except (OSError, json.JSONDecodeError):
        return []


class PreviewArchive(BaseModel):
    id: str
    archived: bool


@app.post("/api/preview/archive")
@_serialized
def preview_archive(req: PreviewArchive):
    if not PREVIEW_ID_RE.match(req.id):
        raise HTTPException(400, "IDが不正です")
    ids = [i for i in _load_archived() if i != req.id]
    if req.archived:
        ids.append(req.id)
    PREVIEWS_DIR.mkdir(exist_ok=True)
    _write_json(PREVIEWS_ARCHIVED, ids, indent=None)
    return {"ok": True}


class PreviewDelete(BaseModel):
    id: str


@app.post("/api/preview/delete")
@_serialized
def preview_delete(req: PreviewDelete):
    meta = _load_previews()
    if req.id not in meta:
        raise HTTPException(404, "発行されていません")
    meta.pop(req.id)
    _save_previews(meta)
    (PREVIEWS_DIR / f"{req.id}.html").unlink(missing_ok=True)
    return {"ok": True}


@app.get("/preview/{pid}")
def preview_page(pid: str):
    # metaに登録済みのIDだけ配信する（パス組み立てをしないので走査の余地がない）
    if not PREVIEW_ID_RE.match(pid) or pid not in _load_previews():
        raise HTTPException(404, "not found")
    f = PREVIEWS_DIR / f"{pid}.html"
    if not f.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(f, media_type="text/html", headers=_user_file_headers(f))


# ---------- プッシュ通知（Web Push / iOS 16.4+のPWA対応） ----------
# 鍵と購読情報はドットファイル（配信除外）に保存。送信はApple/Google等のpushサーバー経由で
# Tailnet外でも届く（ペイロードは暗号化）。ローカルのスクリプトからも
# `curl -X POST 127.0.0.1:PORT/api/push/send -H 'Content-Type: application/json' -d '{...}'` で送れる。

VAPID_PEM = BASE / ".vapid-private.pem"
PUSH_SUBS = BASE / ".push-subs.json"
PUSH_CLAIMS = {"sub": CONFIG["push_contact"]}


def _vapid_public_key() -> str:
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid02, b64urlencode
    if not VAPID_PEM.exists():
        v = Vapid02()
        v.generate_keys()
        v.save_key(str(VAPID_PEM))
    v = Vapid02.from_file(str(VAPID_PEM))
    raw = v.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return b64urlencode(raw)


def _load_subs() -> dict:
    try:
        subs = json.loads(PUSH_SUBS.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {}
    return subs if isinstance(subs, dict) else {}


def _save_subs(subs: dict):
    _write_json(PUSH_SUBS, subs)


@app.get("/api/push/key")
def push_key():
    return {"key": _vapid_public_key()}


@app.post("/api/push/subscribe")
@_serialized
def push_subscribe(sub: dict):
    if "endpoint" not in sub:
        raise HTTPException(400, "invalid subscription")
    subs = _load_subs()
    subs[sub["endpoint"]] = sub
    _save_subs(subs)
    return {"ok": True, "count": len(subs)}


@app.post("/api/push/unsubscribe")
@_serialized
def push_unsubscribe(payload: dict):
    subs = _load_subs()
    subs.pop(payload.get("endpoint", ""), None)
    _save_subs(subs)
    return {"ok": True, "count": len(subs)}


@app.post("/api/push/send")
def push_send(payload: dict):
    """全購読端末へ通知を送る。body: {"title","body","url","tag"}"""
    from pywebpush import WebPushException, webpush
    subs = _load_subs()
    payload = _dialog_lock_notice(payload)
    sess = unread_mod.session_of(payload.get("url", ""))
    if sess:   # 通知を送る会話を未読にし、未読の会話の数をアイコンの数字として APNs に付ける（iOS の合格条件 331）
        with _JSON_LOCK:
            d = unread_mod.mark_notified(UNREAD_FILE, sess)
        payload = {**payload, "badge": unread_mod.count(d, {x["name"] for x in _term_claude_sessions()})[0]}
    apns = _apns_push(payload)   # iOS アプリ（APNs）。Web Push の購読が無くても送る
    if not subs:
        return {"ok": apns["sent"] > 0, "sent": 0, "detail": "購読端末がありません", "apns": apns}
    data = json.dumps({
        "title": payload.get("title", CONFIG["app_name"]),
        "body": payload.get("body", ""),
        "url": payload.get("url", "/"),
        "tag": payload.get("tag", "remotecode"),
    }, ensure_ascii=False)
    sent, dead, errors = 0, [], []
    for endpoint, sub in subs.items():
        try:
            # vapid_claimsはpywebpushが破壊的に書き換えるため毎回コピーを渡す
            # ttl未指定だとデフォルト0になり、Appleのpushサーバーが即時配送
            # できない通知を黙って破棄する（送信は201で成功扱い）
            webpush(subscription_info=sub, data=data, ttl=86400,
                    headers={"Urgency": "high"},
                    vapid_private_key=str(VAPID_PEM), vapid_claims=dict(PUSH_CLAIMS))
            sent += 1
        except WebPushException as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (404, 410):
                dead.append(endpoint)  # 購読切れは掃除する
            else:
                errors.append(f"{code}: {e}"[:200])
        except Exception as e:  # 鍵や購読の形式不正など。この端末だけ飛ばして残りには送る
            errors.append(f"{type(e).__name__}: {e}"[:200])
    if dead:
        # 送信中に subscribe が走っていても消さないよう、読み直した上で掃除する
        with _JSON_LOCK:
            subs = _load_subs()
            for d in dead:
                subs.pop(d, None)
            _save_subs(subs)
    return {"ok": sent > 0 or apns["sent"] > 0, "sent": sent, "removed": len(dead), "errors": errors, "apns": apns}


# ---------- iOS アプリへの通知（APNs。送る処理は apns.py） ----------
# Remote Code iOS が通知の許可を取ると、端末のトークンと環境（TestFlight・App Store は production、
# Xcode から入れたものは sandbox）を /api/push/apns/register に送ってくる。push_send が Web Push と同じ中身を送る
APNS_DEVICES = BASE / ".apns-devices.json"
UNREAD_FILE = BASE / ".push-unread.json"   # 未読の会話（通知を送ってまだ誰も開いていない会話。unread.py）


def _apns_badge_sync() -> dict:
    """いまの未読の会話の数を、アイコンの数字だけの通知で全部の端末に送る"""
    live = {x["name"] for x in _term_claude_sessions()}
    with _JSON_LOCK:
        n = unread_mod.count(unread_mod.load(UNREAD_FILE), live)[0]
    devs = _load_apns_devices()
    r = apns_mod.send_badge(CONFIG, devs, n)
    if r["dead"]:
        with _JSON_LOCK:
            devs = _load_apns_devices()
            for t in r["dead"]:
                devs.pop(t, None)
            _write_json(APNS_DEVICES, devs)
    print(f"[apns] badge={n} sent={r['sent']} errors={r['errors'][:2]}", flush=True)
    return {"count": n, "sent": r["sent"], "errors": r["errors"]}


@app.post("/api/push/badge/sync")
def push_badge_sync():
    """アイコンの数字を、いまの未読の会話の数に付け直す（数字だけの通知）"""
    return _apns_badge_sync()


@app.get("/api/push/badge")
def push_badge():
    """未読の会話の数と名前（アプリのアイコンの数字。iOS の合格条件 331）。閉じた会話は数えず、記録からも消す"""
    sessions = _term_claude_sessions()
    live = {x["name"] for x in sessions}
    titles = {x["name"]: x.get("title") or x["name"] for x in sessions}
    with _JSON_LOCK:
        d = unread_mod.load(UNREAD_FILE)
        dead = [k for k in d if k not in live]
        if dead:
            for k in dead:
                d.pop(k, None)
            unread_mod.save(UNREAD_FILE, d)
    n, names = unread_mod.count(d, live)
    # items は未読の会話の一覧の画面用（名前と題名。iOS の合格条件 332）
    return {"count": n, "sessions": names, "items": [{"name": x, "title": titles.get(x, x)} for x in names]}


def _load_apns_devices() -> dict:
    try:
        d = json.loads(APNS_DEVICES.read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _apns_push(payload: dict) -> dict:
    devs = _load_apns_devices()
    r = apns_mod.send_all(CONFIG, devs, payload)
    if r["dead"]:
        with _JSON_LOCK:   # 送信中に register が走っていても消さないよう、読み直して掃除する
            devs = _load_apns_devices()
            for t in r["dead"]:
                devs.pop(t, None)
            _write_json(APNS_DEVICES, devs)
    if devs or r["errors"]:
        print(f"[apns] sent={r['sent']} removed={len(r['dead'])} errors={r['errors'][:3]}", flush=True)
    return {"sent": r["sent"], "removed": len(r["dead"]), "errors": r["errors"]}


class ApnsRegisterReq(BaseModel):
    token: str
    env: str = "production"
    name: str = ""
    mac: str = ""   # アプリがこの Mac に使っている URL（通知を押したときに切り替える先）
    mac_name: str = ""   # アプリがこの Mac に付けた名前（通知の副題「承認待ち · <名前>」。iOS 343）
    relay_key: str = ""   # 中継で受け取った送る鍵（features.push.via が relay の Mac だけ。dist-api.md 10 章）


@app.post("/api/push/apns/register")
@_serialized
def apns_register(req: ApnsRegisterReq):
    """端末のトークンを覚える（同じトークンは上書き）。ready は鍵がそろっていて送れる状態か"""
    token = req.token.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64,200}", token):
        raise HTTPException(400, "不正なトークン")
    if req.env not in apns_mod.HOSTS:
        raise HTTPException(400, "env は production か sandbox")
    devs = _load_apns_devices()
    mac = req.mac.strip()[:200] if re.match(r"https?://", req.mac.strip()) else ""
    relay_key = req.relay_key.strip()
    if relay_key and not apns_mod.RELAY_KEY.fullmatch(relay_key):
        raise HTTPException(400, "relay_key の形が違います")
    devs[token] = {"env": req.env, "name": req.name[:60], "mac": mac, "mac_name": req.mac_name.strip()[:40],
                   "at": datetime.datetime.now().isoformat(timespec="seconds")}
    if relay_key:
        devs[token]["relay_key"] = relay_key
    _write_json(APNS_DEVICES, devs)
    return {"ok": True, "count": len(devs), "ready": apns_mod.ready(CONFIG)}


class AppLogReq(BaseModel):
    kind: str
    app: str = ""
    text: str


APPLOG_DIR = BASE / "applog"


@app.post("/api/applog")
def applog(req: AppLogReq):
    """iOS アプリが送る、落ちたときの記録（直前の出来事の行・MetricKit のクラッシュの診断）を applog/ に 1 件 1 ファイルで残す（gesture はスワイプの軌跡で、gesture.log に 1 行ずつ）。
    ファイル名はサーバが決める（アプリが送った文字を道に使わない）。古いものは 100 件を超えた分から消す"""
    if req.kind == "gesture":
        # ジェスチャーの軌跡と判定（iOS 条件 397 の縦バーのスワイプ。実機で試した軌跡を後から見る）。1 行ずつ gesture.log に足し、1MB を超えたら半分に詰める
        APPLOG_DIR.mkdir(exist_ok=True)
        log = APPLOG_DIR / "gesture.log"
        with log.open("a", encoding="utf-8") as f:
            f.write(req.text[:4000].replace("\n", " ") + "\n")
        if log.stat().st_size > 1_000_000:
            data = log.read_text(encoding="utf-8", errors="replace")
            log.write_text(data[len(data) // 2:].split("\n", 1)[-1], encoding="utf-8")
        return {"ok": True}
    if req.kind not in ("trail", "metrickit"):
        raise HTTPException(400, "kind は trail か metrickit か gesture")
    if len(req.text) > 2_000_000:
        raise HTTPException(413, "大きすぎます")
    APPLOG_DIR.mkdir(exist_ok=True)
    now = datetime.datetime.now()
    name = now.strftime("%Y%m%d-%H%M%S-%f") + "-" + req.kind + (".json" if req.kind == "metrickit" else ".txt")
    head = "" if req.kind == "metrickit" else req.app[:120].replace("\n", " ") + "\n"
    (APPLOG_DIR / name).write_text(head + req.text, encoding="utf-8")
    for old in sorted(p for p in APPLOG_DIR.iterdir() if p.is_file())[:-100]:
        old.unlink(missing_ok=True)
    return {"ok": True, "file": name}


class ApnsUnregisterReq(BaseModel):
    token: str


@app.post("/api/push/apns/unregister")
@_serialized
def apns_unregister(req: ApnsUnregisterReq):
    devs = _load_apns_devices()
    devs.pop(req.token.strip().lower(), None)
    _write_json(APNS_DEVICES, devs)
    return {"ok": True, "count": len(devs)}


@app.post("/api/push/test")
def push_test():
    """テスト通知を送る（アプリの設定の「テスト通知を送る」）。この Mac に登録した端末すべてに届く"""
    r = push_send({"title": "テスト通知", "kind": "テスト", "body": "Remote Code からの通知が届いています",
                   "url": "/", "tag": "push-test"})
    return {"ok": bool(r.get("ok")), "detail": r.get("detail", ""), "apns": r.get("apns")}


@app.get("/api/push/apns/status")
def apns_status():
    """鍵がそろっているか・登録済みの端末の数（鍵の中身やトークンは返さない）"""
    return {"ready": apns_mod.ready(CONFIG), "devices": len(_load_apns_devices())}


# ---------- iOSビューポート固着の調査ログ（原因確定後に撤去する） ----------
# iPhone実機でしか再現しないタブバー固着の実測値をクライアントが送ってくる。
# ローカルの固定ファイルに追記するだけで、パスや内容の指定は受け付けない
VVLOG = BASE / "vvdebug.log"


@app.post("/api/debug/vvlog")
def debug_vvlog(payload: dict):
    line = json.dumps(
        {"at": datetime.datetime.now().isoformat(timespec="seconds"), **payload},
        ensure_ascii=False)
    if len(line) > 32768:
        raise HTTPException(413, "too large")
    if VVLOG.exists() and VVLOG.stat().st_size > 2_000_000:
        VVLOG.write_text("")  # 肥大化したら古い分は捨てる
    with VVLOG.open("a") as fp:
        fp.write(line + "\n")
    return {"ok": True}


# ---------- macOSの許可ダイアログ監視（dialogwatch） ----------
# Claude Codeは更新ごとに ~/.local/share/claude/versions/<版> の新しいパスに入るため、
# macOSのプライバシー保護（TCC）が別アプリとみなし「"2.1.x"がデスクトップフォルダ内の
# ファイルにアクセスしようとしています」等のダイアログを画面中央に出す（既知の問題:
# anthropics/claude-code #36675 #41297 #61233）。スマホからは押せず、押されるまで
# Claudeが止まる。scripts/dialogwatch.swift（setup.shがビルドしてlaunchd登録）が画面を
# 監視してプッシュ通知し、アクセシビリティ許可があれば本文を読んで自動で「許可」を押す。
# ここはその状態ファイルの読み出しと押下指示のファイル渡しだけ（サーバー自身は
# アクセシビリティ権限を持たない）。macOS以外ではバイナリが無く、画面にも出ない。
DIALOG_DIR = BASE / ".dialogwatch"
DIALOG_BIN = DIALOG_DIR / "dialogwatch"
DIALOG_STATE = DIALOG_DIR / "state.json"
DIALOG_CMD = DIALOG_DIR / "cmd.json"
DIALOG_LABEL = f"{JOBS_PREFIX}dialogwatch"
DIALOG_STALE_SECS = 30   # 状態ファイルがこれより古ければ監視が止まっているとみなす
DIALOG_PENDING = DIALOG_DIR / "pending.json"   # 画面ロック中に受けた押下指示の予約
DIALOG_PENDING_TTL = 30 * 60   # 予約の有効期限（秒）。残り続けると後日の別ダイアログを押してしまう
# ~/.local/bin/claude のハードリンク化でTCCの記録パスを固定する対策は 2026-09-28 にやめた
# （Claude Code 2.1.282以降の更新処理がハードリンクを利用者のランチャーとみなして触らず、
# 更新が止まるため）。更新ごとのダイアログは自動許可（dialog_auto_allow）で押す。


def _screen_locked() -> bool:
    """画面ロック中か。ロック中はmacOSがダイアログのボタン要素を外部（アクセシビリティAPI）に
    見せないため、dialogwatchは読めず押せない（2026-09-21に実測）"""
    try:
        r = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True, timeout=5)
        return '"IOConsoleLocked" = Yes' in r.stdout
    except Exception:
        return False


def _dialog_lock_notice(payload: dict) -> dict:
    """dialogwatchの検知通知（tag=macdialog）がロック中に来たら文面を差し替える。
    ロック中は本文が「UserNotificationCenter」程度しか読めず、「許可を押す」での解除案内も
    実際には効かない。解除後は本文が読めてシグネチャが変わるので、dialogwatchが改めて検知して
    自動許可する（dialogwatch.swiftは再ビルドで署名が変わりアクセシビリティ許可の入れ直しに
    なるため、文面の調整はサーバー側で行う）"""
    if payload.get("tag") != "macdialog" or not _screen_locked():
        return payload
    body = ("ロック解除後に自動で許可します" if CONFIG["dialog_auto_allow"]
            else "Remote Codeホームの「許可を押す」で予約すると、ロック解除後に押します")
    return {**payload, "title": "Mac がロック中のため、ダイアログを押せません", "body": body}


def _dialog_pending() -> dict | None:
    try:
        return json.loads(DIALOG_PENDING.read_text())
    except Exception:
        return None


def _dialog_pending_loop():
    """ロック中に予約された押下を、ロック解除後にダイアログのボタンが読めた時点で実行する"""
    while True:
        try:
            p = _dialog_pending()
            if p:
                st = _dialog_state()
                locked = _screen_locked()
                expired = time.time() - float(p.get("at") or 0) > DIALOG_PENDING_TTL
                # 予約時に見えていたダイアログの pid。別のダイアログには使わない
                pids = set(p.get("pids") or [])
                current = {d.get("pid") for d in st.get("dialogs", []) if d.get("buttons")}
                if expired or (not st.get("present") and not locked):
                    DIALOG_PENDING.unlink(missing_ok=True)   # 期限切れ、または Mac側で操作済み
                elif not locked and current:
                    if not pids or pids & current:
                        DIALOG_CMD.write_text(json.dumps({"action": "press", "button": p.get("button", "allow")}))
                    DIALOG_PENDING.unlink(missing_ok=True)   # 別のダイアログなら押さずに予約を消す
        except Exception:
            pass
        time.sleep(3)


@app.on_event("startup")
def start_dialog_pending():
    if DIALOG_BIN.exists():
        threading.Thread(target=_dialog_pending_loop, daemon=True).start()


def _dialog_state() -> dict:
    try:
        return json.loads(DIALOG_STATE.read_text())
    except Exception:
        return {}


def _dialog_job_pid() -> str | None:
    try:
        r = subprocess.run(["launchctl", "list", DIALOG_LABEL],
                           capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        if '"PID"' in line:
            return line.split("=")[-1].strip(" ;")
    return None


@app.get("/api/dialog/status")
def dialog_status():
    if not DIALOG_BIN.exists():
        return {"supported": False}
    st = _dialog_state()
    pid = _dialog_job_pid()
    age = None
    try:
        age = time.time() - datetime.datetime.fromisoformat(st["ts"]).timestamp()
    except Exception:
        pass
    return {
        "supported": True, **st,
        "job_running": bool(pid and pid != "-"),
        "stale": age is None or age > DIALOG_STALE_SECS,
        "age": None if age is None else round(age),
        "auto_allow": bool(CONFIG["dialog_auto_allow"]),
        "binary": str(DIALOG_BIN),
        "screen_locked": _screen_locked(),
        "pending_press": _dialog_pending(),
        "unlock_ready": _unlock_ready(),
        "auto_unlock": bool(CONFIG["dialog_auto_unlock"]),
    }


def _unlock_ready() -> bool:
    """キーチェーンに解除用パスワードが登録済みか（値は読まない。存在確認だけ）"""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", CONFIG["dialog_unlock_service"]],
                           capture_output=True, text=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def _dialog_command(cmd: dict, wait: float = 12.0) -> dict:
    """監視プロセスに指示を渡し、state.json の last_action が更新されるまで待って返す"""
    before = _dialog_state().get("last_action", {}).get("ts")
    DIALOG_CMD.write_text(json.dumps(cmd))
    for _ in range(int(wait / 0.5)):
        time.sleep(0.5)
        la = _dialog_state().get("last_action", {})
        if la.get("ts") and la.get("ts") != before:
            return {"ok": bool(la.get("ok")), **la}
    if DIALOG_CMD.exists():
        DIALOG_CMD.unlink(missing_ok=True)
        raise HTTPException(503, "監視プロセスが応答しません（ジョブが停止している可能性）")
    raise HTTPException(504, "結果を取得できませんでした")


@app.post("/api/dialog/unlock")
def dialog_unlock():
    """Macの画面ロックを解除する（dialogwatchがキーチェーンのパスワードをロック画面に入力）。
    解除は監視間隔3秒 + 画面を起こす約3秒 + 判定5秒を見込む"""
    if not DIALOG_BIN.exists():
        raise HTTPException(404, "この環境では使えません")
    if not _screen_locked():
        return {"ok": True, "action": "unlock", "detail": "ロックされていません"}
    if not _unlock_ready():
        raise HTTPException(409, f"キーチェーンに {CONFIG['dialog_unlock_service']} がありません（README「画面ロックの解除」）")
    return _dialog_command({"action": "unlock"}, wait=20.0)


@app.post("/api/dialog/relock")
def dialog_relock():
    """画面を消してロックする（画面スリープ＝即ロックの設定が前提）"""
    if not DIALOG_BIN.exists():
        raise HTTPException(404, "この環境では使えません")
    return _dialog_command({"action": "relock"})


# ---------- 予定の再起動（authrestart ＋ 一度だけのパスワードで自動ログイン） ----------
# fdesetup authrestart は FileVault の解除だけを飛ばし、ログイン画面で止まる。scripts/authrestart.py は再起動の前に
# loginwindow-type --arm-autologin でパスワードを 1 回分だけ置き、起動後にログイン画面の常駐
# （scripts/loginwindow-type-setup.sh が入れる com.remotecode.loginwindow-type）が読んで消して打つ。
# 2026-11-25 の試験 1b で、再起動の始まりから約 55 秒で人の手なしに Remote Code まで戻った
LWT_BIN = Path("/usr/local/libexec/remotecode/loginwindow-type")
LWT_PLIST = Path("/Library/LaunchAgents/com.remotecode.loginwindow-type.plist")
RESTART_SCRIPT = BASE / "scripts" / "authrestart.py"
RESTART_LOG = BASE / "restart.log"
_restart = {"at": None, "proc": None}


def _cmd_out(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return ""


def _autologin_user() -> str:
    """macOS の自動ログイン（システム設定の「自動ログイン」。/etc/kcpassword とログイン画面の設定）の利用者。無ければ空"""
    if not Path("/etc/kcpassword").exists():
        return ""
    return _cmd_out(["defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser"])


# 画面の文（アプリが出す）。古いアプリは自前の文（FileVault の解除の話）を出す
RESTART_TEXT = {
    "authrestart": {"note": "FileVault の解除とログインは自動で行います。外出先からでも、Remote Code が使えるところまで戻ります",
                    "confirm": "1 分後に再起動します。FileVault の解除とログインは自動で行い、約 2 分でまた使えるようになります。Mac で実行中の会話とアプリは終了します。"},
    "plain": {"note": "ログインは自動で行います。外出先からでも、Remote Code が使えるところまで戻ります",
              "confirm": "1 分後に再起動します。ログインは自動で行い、約 2 分でまた使えるようになります。Mac で実行中の会話とアプリは終了します。"},
}


def _restart_status() -> dict:
    """再起動の道は 2 つ。
    authrestart: FileVault がオンの Mac。FileVault の解除を飛ばして再起動し、ログイン画面で一度だけのパスワードを打つ（2026-11-25 に画面のある Mac で確かめた）。
    plain: FileVault がオフで macOS の自動ログインが入っている Mac。普通に再起動すれば自動でログインして戻る
    （2026-11-26 に画面のない Mac で確かめた）"""
    filevault = _cmd_out(["fdesetup", "isactive"]) == "true"
    authrestart = _cmd_out(["fdesetup", "supportsauthrestart"]) == "true"
    unlock = _unlock_ready()
    autologin = LWT_BIN.exists() and LWT_PLIST.exists()
    mac_autologin = _autologin_user() == getpass.getuser()
    mode = "authrestart" if filevault else "plain"
    p = _restart["proc"]
    if _restart.get("mode") == "plain":
        scheduled = _restart["at"] if _cmd_out(["pgrep", "-f", "shutdown -r"]) else None
    else:
        scheduled = _restart["at"] if (p is not None and p.poll() is None) else None
    why = ""
    if not filevault:
        if not mac_autologin:
            why = "FileVault がオフで、自動ログインも入っていません（再起動の後にログイン画面で止まります）"
        elif not unlock:
            why = f"キーチェーンに {CONFIG['dialog_unlock_service']} がありません"
    elif not authrestart:
        why = "この Mac は FileVault の解除を飛ばす再起動（authrestart）に対応していません"
    elif not unlock:
        why = f"キーチェーンに {CONFIG['dialog_unlock_service']} がありません"
    elif not autologin:
        why = "ログイン画面の常駐が入っていません（scripts/loginwindow-type-setup.sh）"
    return {"ready": not why, "why": why, "mode": mode, **RESTART_TEXT[mode],
            "filevault": filevault, "authrestart": authrestart, "unlock_ready": unlock,
            "autologin_ready": autologin, "mac_autologin": mac_autologin, "scheduled_at": scheduled}


@app.get("/api/mac/restart")
def mac_restart_status():
    """予定の再起動ができるか（ready と、できない理由 why）と、予約中ならその時刻"""
    return _restart_status()


class MacRestartReq(BaseModel):
    delay_minutes: int = 1


@app.post("/api/mac/restart")
def mac_restart(req: MacRestartReq):
    """FileVault の解除を飛ばして再起動し、ログイン画面で自動でログインする（scripts/authrestart.py）。
    応答を返せるよう、再起動は 1 分以上あとにする。予約が入ったか（shutdown が動き出したか）を 20 秒まで待って返す"""
    st = _restart_status()
    if st["scheduled_at"]:
        raise HTTPException(409, f"もう再起動を予約しています（{st['scheduled_at']}）")
    if not st["ready"]:
        raise HTTPException(409, st["why"])
    delay = max(1, min(10, int(req.delay_minutes)))
    if st["mode"] == "plain":
        return _plain_restart(delay)
    log = open(RESTART_LOG, "a")
    log.write(f"----- {datetime.datetime.now().isoformat(timespec='seconds')} 予定の再起動（{delay} 分後）\n")
    log.flush()
    start = RESTART_LOG.stat().st_size   # この回の出力だけを見る

    def new_lines() -> str:
        with open(RESTART_LOG, "rb") as f:
            f.seek(start)
            return f.read().decode(errors="replace")

    p = subprocess.Popen([sys.executable, "-I", "-u", str(RESTART_SCRIPT), str(delay),
                          "--service", CONFIG["dialog_unlock_service"]],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    log.close()
    for _ in range(40):
        time.sleep(0.5)
        if p.poll() is not None:
            tail = new_lines().strip().splitlines()[-4:]
            raise HTTPException(500, "再起動を予約できませんでした: " + " / ".join(tail))
        if "fdesetup authrestart を呼ぶ" in new_lines() and _cmd_out(["pgrep", "-f", "shutdown -r"]):
            at = (datetime.datetime.now() + datetime.timedelta(minutes=delay)).isoformat(timespec="seconds")
            _restart.update(at=at, proc=p, mode="authrestart")
            return {"ok": True, "at": at,
                    "detail": f"{delay} 分後に再起動します。FileVault の解除とログインは自動で行い、約 1 分で戻ります"}
    p.kill()
    raise HTTPException(504, "再起動の予約を確認できませんでした（restart.log）")


def _plain_restart(delay: int) -> dict:
    """FileVault がオフで自動ログインの Mac: shutdown -r +N で予約する。パスワードはキーチェーン（画面ロックの解除と同じ項目）から読み、
    sudo の標準入力に渡す（引数・記録に出さない）。予約は shutdown が後ろに残ったかで確かめる"""
    with open(RESTART_LOG, "a") as log:
        log.write(f"----- {datetime.datetime.now().isoformat(timespec='seconds')} 予定の再起動（普通の再起動、{delay} 分後）\n")
    try:
        pw = subprocess.run(["security", "find-generic-password", "-s", CONFIG["dialog_unlock_service"], "-w"],
                            capture_output=True, text=True, timeout=10).stdout.rstrip("\n")
    except Exception:
        pw = ""
    if not pw:
        raise HTTPException(500, f"キーチェーンの {CONFIG['dialog_unlock_service']} を読めませんでした")
    r = subprocess.run(["sudo", "-S", "-k", "-p", "", "/sbin/shutdown", "-r", f"+{delay}"],
                       input=pw + "\n", capture_output=True, text=True, timeout=20)
    pw = ""
    with open(RESTART_LOG, "a") as log:
        log.write(f"shutdown -r +{delay}: 終了コード {r.returncode} {r.stdout.strip()} {r.stderr.strip()}\n")
    for _ in range(20):
        if _cmd_out(["pgrep", "-f", "shutdown -r"]):
            at = (datetime.datetime.now() + datetime.timedelta(minutes=delay)).isoformat(timespec="seconds")
            _restart.update(at=at, proc=None, mode="plain")
            return {"ok": True, "at": at, "detail": f"{delay} 分後に再起動します。ログインは自動で行い、約 2 分で戻ります"}
        time.sleep(0.5)
    raise HTTPException(500, "再起動を予約できませんでした（restart.log）")


class DialogPressReq(BaseModel):
    button: str = "allow"   # allow / deny / ボタンの表示名そのもの
    # アプリで本人が見た窓の文（texts を改行でつないだもの）。あれば、文が同じ窓のボタンだけを押す
    # （窓ごとの実物のボタン。iOS の合格条件 416。古いアプリは送らない）
    expect: str = ""


@app.post("/api/dialog/press")
def dialog_press(req: DialogPressReq):
    """監視プロセスにボタン押下を指示し、結果（state.jsonのlast_action）を待って返す"""
    if not DIALOG_BIN.exists():
        raise HTTPException(404, "この環境では使えません")
    if len(req.button) > 40:
        raise HTTPException(400, "button名が長すぎます")
    if len(req.expect) > 4000:
        raise HTTPException(400, "窓の文（expect）が長すぎます")
    if _screen_locked():
        pids = [d.get("pid") for d in _dialog_state().get("dialogs", []) if d.get("pid") is not None]
        _write_json(DIALOG_PENDING, {"button": req.button, "at": time.time(), "pids": pids,
                                     "ts": datetime.datetime.now().isoformat(timespec="seconds")}, indent=None)
        return {"ok": False, "pending": True, "button": req.button,
                "detail": "Macの画面がロック中のため、いまは押せません（macOSがボタンを外部に見せない）。ロック解除後に自動で押します（予約済み）"}
    cmd = {"action": "press", "button": req.button}
    if req.expect:
        cmd["expect"] = req.expect
    return _dialog_command(cmd, wait=8.0)   # 監視間隔3秒 + 押下後の再スキャン1秒


class DialogAuthReq(BaseModel):
    expect: str   # アプリで本人が見た窓の文（texts を改行でつないだもの）。同じ文の窓にだけ打つ


@app.post("/api/dialog/auth")
def dialog_auth(req: DialogAuthReq):
    """認証の窓（SecurityAgent。「パスワードを入力して許可」）に、キーチェーンのログインパスワードを
    入れて許可を押す（Remote Code iOS の合格条件 333）。
    本人がアプリで押したときだけ呼ばれる。自動許可・予約では使わない。
    本人が文を読んだ窓にだけ打つため、expect（見た文）を必ず受け取る（ロック中は文が読めない）。
    見た後にロックがかかっていたら dialogwatch が先にロックを外す（監視間隔3秒 + 解除約11秒 + 入力と確認約8秒）"""
    if not DIALOG_BIN.exists():
        raise HTTPException(404, "この環境では使えません")
    if not req.expect.strip() or len(req.expect) > 2000:
        raise HTTPException(400, "窓の文（expect）が要ります。ロック中は文が読めないので、先にロックを外して文を見てから押す")
    if not _unlock_ready():
        raise HTTPException(409, f"キーチェーンに {CONFIG['dialog_unlock_service']} がありません（README「画面ロックの解除」）")
    if not _screen_locked():
        st = _dialog_state()
        if not any(d.get("owner") == "SecurityAgent" for d in st.get("dialogs", [])):
            raise HTTPException(409, "パスワードを入れる窓（SecurityAgent）が出ていません")
    return _dialog_command({"action": "auth", "expect": req.expect}, wait=30.0)


# 入力欄のある窓に値を入れて押す（iOS の合格条件 416）。
# 値（パスワードを含む）はファイルに書かない。サーバーの中に 30 秒だけ持ち、監視プロセスへは使い切りのトークンだけを
# cmd.json で渡す。監視プロセスはトークンで /api/dialog/fill-values から 1 回だけ受け取る。値は記録にも書かない
_FILL_VALUES: dict = {}   # トークン → (期限, 値の並び)
_FILL_LOCK = threading.Lock()
FILL_KINDS = ("text", "secure", "area", "check")


class DialogFillValue(BaseModel):
    index: int                 # 窓の入力欄の番号（/api/dialog/status の dialogs[].fields の並び）
    kind: str                  # text・secure・area・check（欄の並びが替わっていないかの確かめ）
    value: str | None = None   # 打つ値（text・secure・area）
    login: bool = False        # パスワードの欄に Mac のログインパスワード（キーチェーン）を入れる
    on: bool | None = None     # チェックボックスの入り切り


class DialogFillReq(BaseModel):
    expect: str                # アプリで本人が見た窓の文。同じ文の窓にだけ入れる
    button: str                # 入れた後に押すボタンの表示名
    values: list[DialogFillValue] = []


@app.post("/api/dialog/fill")
def dialog_fill(req: DialogFillReq):
    """入力欄のある窓に値を入れてから、そのボタンを押す。本人がアプリで押したときだけ呼ばれる（自動では入れない）。
    見た後にロックがかかっていたら監視プロセスが先に外す（監視間隔3秒 + 解除約11秒 + 入力と確かめ約10秒）"""
    if not DIALOG_BIN.exists():
        raise HTTPException(404, "この環境では使えません")
    if not req.expect.strip() or len(req.expect) > 4000:
        raise HTTPException(400, "窓の文（expect）が要ります")
    if not req.button.strip() or len(req.button) > 60:
        raise HTTPException(400, "押すボタンの名前（button）が要ります")
    if len(req.values) > 20 or any(len(v.value or "") > 2000 or v.kind not in FILL_KINDS for v in req.values):
        raise HTTPException(400, "入れる値の形が違います")
    if any(v.login for v in req.values) and not _unlock_ready():
        raise HTTPException(409, f"キーチェーンに {CONFIG['dialog_unlock_service']} がありません（README「画面ロックの解除」）")
    if not _screen_locked():
        st = _dialog_state()
        if not any("\n".join(d.get("texts") or []) == req.expect for d in st.get("dialogs", [])):
            raise HTTPException(409, "アプリで見た窓がもうありません（閉じたか、文が替わりました）")
    token = uuid.uuid4().hex + uuid.uuid4().hex
    with _FILL_LOCK:
        now = time.time()
        for k in [k for k, (exp, _v) in _FILL_VALUES.items() if exp < now]:
            _FILL_VALUES.pop(k, None)
        _FILL_VALUES[token] = (now + 30, [{"index": v.index, "kind": v.kind, "value": v.value or "", "login": v.login,
                                           "on": bool(v.on)} for v in req.values])
    try:
        return _dialog_command({"action": "fill", "expect": req.expect, "button": req.button, "token": token}, wait=40.0)
    finally:
        with _FILL_LOCK:
            _FILL_VALUES.pop(token, None)


@app.get("/api/dialog/fill-values")
def dialog_fill_values(token: str, request: Request):
    """監視プロセス（同じ Mac）が、入れる値をトークンで 1 回だけ受け取る。tailscale serve を通った要求
    （転送の見出しつき）と、ほかの機械からの要求は断る"""
    h = request.headers
    if (request.client is None or request.client.host not in ("127.0.0.1", "::1")
            or h.get("x-forwarded-for") or h.get("tailscale-user-login") or h.get("x-forwarded-proto")):
        raise HTTPException(403, "この Mac の監視プロセスだけが受け取れます")
    with _FILL_LOCK:
        item = _FILL_VALUES.pop(token, None)
    if not item or item[0] < time.time():
        raise HTTPException(404, "トークンが違うか、期限切れです")
    return {"values": item[1]}


class DialogAutoReq(BaseModel):
    enabled: bool


@app.post("/api/dialog/auto-allow")
@_serialized
def dialog_auto_allow(req: DialogAutoReq):
    cfg_path = BASE / "config.json"
    cfg = _cfg_for_update()
    cfg["dialog_auto_allow"] = req.enabled
    _write_json(cfg_path, cfg, indent=2, newline=True)
    CONFIG["dialog_auto_allow"] = req.enabled   # 監視プロセスはconfig.jsonを毎周期読む
    return {"ok": True, "auto_allow": req.enabled}


@app.post("/api/dialog/test")
def dialog_test():
    """動作確認用: Macの画面にテスト用ダイアログを出す（45秒で自動で消える）。
    本文に claude を含めるので自動許可の判定も通る"""
    if not DIALOG_BIN.exists():
        raise HTTPException(404, "この環境では使えません")
    script = ('display dialog "テスト: \\"claude\\" の許可ダイアログの代わり（45秒で消えます）" '
              'buttons {"許可しない", "許可"} default button "許可" giving up after 45')
    subprocess.Popen(["osascript", "-e", script],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True}


# ---------- 接続診断（scripts/netdiag.py） ----------
_client_seen: dict = {}   # 要求の送り元（IP）→ 最後に届いた時刻。iPhone からの要求が止まった時刻を診断に出す


@app.middleware("http")
async def remember_client(request, call_next):
    if request.client and request.client.host:
        _client_seen[request.client.host] = time.time()
    return await call_next(request)


@app.get("/api/diag")
def diag():
    """段ごとの判定（Mac のネットワーク・インターネット・名前の引き・Tailscale・iPhone への道・サーバ・会話）と直近 24 時間の切断。
    観測に数秒かかる（ゲートウェイへの ping と HTTPS）。記録は launchd の netlog が 30 秒ごとに netlog/ へ"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("netdiag", BASE / "scripts" / "netdiag.py")
    nd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nd)
    r = nd.report()
    ip = r["probe"].get("phone_ip")
    seen = _client_seen.get(ip) if ip else None
    r["phone_last_request_secs"] = None if seen is None else int(time.time() - seen)
    return r


# 静的ファイルは毎回再検証させる（スマホが古いapp.jsを掴んだままHTMLだけ更新される事故の防止。
# ETag付きなので実転送は変更時のみ）
@app.middleware("http")
async def no_stale_static(request, call_next):
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# ---------- 声での入力（会話画面の「話す」ボタン） ----------
if (BASE / "voice.py").exists():   # ブラウザ用の画面の部品。配る物には入れていない
    try:
        import voice
        voice.register(app, CONFIG)
    except Exception as e:
        print(f"voice の読み込みに失敗: {e}")


# ---------- 提案（suggest.py） ----------
# 取り元（config.json の suggest.sources）を期限ごとに動かし、新しい連絡から提案を見つけたら、提案ごとに Claude の会話を
# 最初の発言つきで始める。会話が AskUserQuestion で止まると、いつもの通知（承認待ち）がアプリに届き、本人はボタンで答える。
# 取り元が続けて失敗したときだけ、ここから通知する。

SUGGEST_DIR = BASE / ".suggest"
SUGGEST_STATE = SUGGEST_DIR / "state.json"
SUGGEST_CFG = suggest_mod.config(CONFIG.get("suggest") or {}, DIRS, HOME)
_suggest_lock = threading.Lock()


def _suggest_spawn(title: str, prompt: str) -> str:
    cwd = _usable_dir(SUGGEST_CFG["session_dir"])
    if cwd is None:
        raise RuntimeError(f"suggest.session_dir が使えません: {SUGGEST_CFG['session_dir']}")
    SUGGEST_DIR.mkdir(exist_ok=True)
    name = _auto_session_name("suggest")
    _forget_session_name(name)
    pf = SUGGEST_DIR / f"prompt-{name}-{int(time.time())}.txt"
    pf.write_text(prompt)
    for old in sorted(SUGGEST_DIR.glob("prompt-*.txt"), key=lambda x: x.stat().st_mtime)[:-50]:
        old.unlink(missing_ok=True)   # 最初の発言の控えは新しい 50 件だけ残す
    _spawn_session(name, cwd, model=SUGGEST_CFG["session_model"] or None, prompt_file=pf)
    with _JSON_LOCK:
        titles = _load_titles()
        titles[name] = title[:40]
        _write_json(TITLES_FILE, titles)
    print(f"[suggest] 会話を作りました {name}: {title}", flush=True)
    return name


def _suggest_run(**kw) -> dict:
    if not _suggest_lock.acquire(blocking=False):
        raise HTTPException(409, "提案の処理を実行中です")
    try:
        live = set(run([TMUX, "list-sessions", "-F", "#{session_name}"], quiet=True).splitlines())
        r = suggest_mod.run_cycle(SUGGEST_CFG, SUGGEST_STATE, claude_bin=CLAUDE_BIN, spawn=_suggest_spawn,
                                  live_sessions=live, **kw)
    finally:
        _suggest_lock.release()
    for a in r["alerts"]:
        push_send({"title": "提案の取り元が停止しています", "kind": "提案",
                   "body": f"{a['source']}: {a['error']}", "url": "/", "tag": f"suggest-fail-{a['source']}"})
    if r["ran"] or r["new_items"] or r["spawned"] or r["errors"]:
        print(f"[suggest] 取り元={r['ran']} 新しい連絡={r['new_items']} 提案={r['suggested']} 会話={r['spawned']} "
              f"見送り={r['skipped'][:5]} 失敗={r['errors'][:3]}", flush=True)
    return r


def _suggest_loop():
    time.sleep(20)   # 起動の直後は、ほかの初期化を先に済ませる
    while True:
        try:
            _suggest_run()
        except HTTPException:
            pass   # 手で動かした処理が動いている
        except Exception as e:   # 提案は補助機能。常駐は止めない
            print(f"[suggest] 失敗: {e!r}", flush=True)
        time.sleep(30)


@app.on_event("startup")
def start_suggest():
    if SUGGEST_CFG["enabled"]:
        threading.Thread(target=_suggest_loop, daemon=True).start()
        print(f"[suggest] 開始: 取り元 {[s['name'] for s in SUGGEST_CFG['sources']]}", flush=True)


@app.get("/api/suggest")
def suggest_status():
    """提案の様子（取り元ごとの最後の実行・失敗、待っている提案、開いている提案の会話、最近の出来事）"""
    return suggest_mod.status(SUGGEST_CFG, SUGGEST_STATE)


class SuggestRun(BaseModel):
    source: str = ""     # 空なら全部の取り元
    force: bool = True   # 期限を待たずに動かす


@app.post("/api/suggest/run")
def suggest_run(req: SuggestRun):
    """取り元をいま動かす（試すとき・アプリの「いま確認」用）"""
    if not SUGGEST_CFG["sources"]:
        raise HTTPException(400, "config.json に suggest.sources がありません")
    return _suggest_run(only=req.source, force=req.force)


class SuggestInject(BaseModel):
    text: str
    sender: str = "試験"
    where: str = "試験"


@app.post("/api/suggest/inject")
def suggest_inject(req: SuggestInject):
    """取り元を通さずに 1 件の連絡を判定へ渡す（判定から会話までを試す）。見た連絡の記録には足さない"""
    text = req.text.strip()
    if not text or len(text) > 2000:
        raise HTTPException(400, "text は 1〜2000 字")
    iid = uuid.uuid4().hex[:12]
    item = {"id": iid, "gid": f"inject:{iid}", "source": "inject", "injected": True, "from": req.sender[:50],
            "where": req.where[:50], "time": datetime.datetime.now().isoformat(timespec="minutes"), "text": text}
    return _suggest_run(only="\x00", inject=[item])


# ---------- アクセストークンと使える機能（rc_auth.py。工程表 4-2・4-5） ----------
# Tailscale 越しの要求を端末ごとのアクセストークンで照合する。auth.json が無いサーバ（今まで使っていた Mac）は open（照合しない）で
# 始まり、アプリとブラウザにアクセストークンを配ってから required に切り替える。導入のスクリプトで入れた Mac は required で始まる。

# auth_trust_local を false にすると Mac の中の要求も照合する（試しのサーバにシミュレータからつなぐ時だけ。既定は true）
AUTH = rc_auth.Store(BASE / "auth.json", trust_local=CONFIG.get("auth_trust_local", True) is not False)
if AUTH.ensure("open"):
    print("[auth] auth.json を作りました（open: 照合しない。required への切り替えは scripts/rc-auth.py mode required）", flush=True)
print(f"[auth] mode={AUTH.mode} アクセストークン={len(AUTH.devices())}", flush=True)


def _server_version() -> dict:
    v = (BASE / "VERSION").read_text().strip() if (BASE / "VERSION").exists() else "0.0.0"
    return {"version": v, "commit": run(["git", "-C", str(BASE), "rev-parse", "--short", "HEAD"], quiet=True)}


SERVER_VERSION = _server_version()
_FEATURES_CACHE: dict = {"at": 0.0, "value": None}
# 切ってあれば外からの要求を 403 で断る口（長い頭から先に見る）
FEATURE_PATHS = [
    ("/api/dialog/unlock", "unlock"), ("/api/dialog/relock", "unlock"), ("/api/dialog/", "dialogs"),
    ("/api/mac/restart", "restart"), ("/api/progress", "progress"),
    ("/api/ext/mactab/", "mactab"), ("/api/ext/mackeys/", "mactab"),
    ("/api/voice/", "voice"), ("/api/suggest", "suggest"), ("/api/cards", "cards"),
]


# 切ってあっても通す口（GET）
FEATURE_STATUS_PATHS = {"/api/voice/status", "/api/dialog/status", "/api/ext/mactab/status", "/api/ext/mackeys/status",
                        "/api/ext/mactab/ready",
                        "/api/suggest", "/api/mac/restart"}
# 切ってあっても通す口（POST）。Mac タブは、許可が無くて off のときもアプリが許可の窓を出せるように通す（4-11、dist-api.md 3 章）
FEATURE_ALWAYS_POST = {"/api/ext/mactab/prompt"}


def _route_endpoint(path: str):
    for r in app.routes:
        if getattr(r, "path", None) == path and getattr(r, "endpoint", None):
            return r.endpoint
    return None


def _claude_state() -> dict:
    """この Mac の Claude Code が使えるか（入っていて、ログインしているか）。審査用のデモは Claude にログインしない（工程表 2 章）。
    ログインは ~/.claude.json の oauthAccount か、API キー（環境変数・settings の apiKeyHelper）で見る（推し量り。外れたら会話の画面に出る）"""
    if not (shutil.which(CLAUDE_BIN) or (Path(CLAUDE_BIN).is_file() and os.access(CLAUDE_BIN, os.X_OK))):
        return {"on": False, "v": 1, "why": "この Mac に Claude Code が入っていません"}
    try:
        logged = bool(json.loads((HOME / ".claude.json").read_text()).get("oauthAccount"))
    except (OSError, ValueError):
        logged = False
    if not logged:
        try:
            logged = bool(json.loads((HOME / ".claude" / "settings.json").read_text()).get("apiKeyHelper"))
        except (OSError, ValueError):
            pass
    logged = logged or bool(os.environ.get("ANTHROPIC_API_KEY"))
    return {"on": True, "v": 1} if logged else {"on": False, "v": 1, "why": "この Mac の Claude Code はログインしていません"}


INSTALL_ID_FILE = BASE / ".install-id"


def _install_id() -> str:
    """この導入の印（中継が、端末と Mac の組ごとに送る鍵を分けるのに使う。秘密ではない）。初めて要るときに作る"""
    try:
        v = INSTALL_ID_FILE.read_text().strip()
        if re.fullmatch(r"[0-9a-f]{32}", v):
            return v
    except OSError:
        pass
    v = secrets.token_hex(16)
    INSTALL_ID_FILE.write_text(v + "\n")
    return v


_MACTAB_CACHE: dict = {"at": 0.0, "value": None}


def _mactab_feature() -> dict:
    """Mac タブが使えるか（/api/features の mactab）。使えないあいだは 2 秒ごとに見直す。
    システム設定で許可を入れた直後に、アプリの「もう一度確かめる」で入に替わるように（流れ B 2026-12-02）"""
    now = time.time()
    v = _MACTAB_CACHE["value"]
    if v is not None and now - _MACTAB_CACHE["at"] < (30 if v.get("on") else 2):
        return v
    mr = _route_endpoint("/api/ext/mactab/ready")
    if mr:
        try:
            r = mr() or {}
            v = {"on": True, "v": 1} if r.get("on") else {"on": False, "why": r.get("why") or "Mac タブを使えません"}
        except Exception:
            v = {"on": False, "why": "Mac タブを使えません"}
    elif _route_endpoint("/api/ext/mactab/status"):
        v = {"on": True, "v": 1}
    else:
        v = {"on": False, "why": "Mac タブの部品が入っていません"}
    _MACTAB_CACHE.update(at=now, value=v)
    return v


def _features() -> dict:
    """使える口と機能（dist-api.md 3 章の /api/features）。30 秒は同じ値を使う。
    ただし Mac タブが切のあいだは、その見直し（2 秒ごと）で値が替わったら作り直す"""
    now = time.time()
    cached = _FEATURES_CACHE["value"]
    if cached is not None and now - _FEATURES_CACHE["at"] < 30:
        m = cached["features"].get("mactab") or {}
        if m.get("on") or (CONFIG.get("features") or {}).get("mactab") is False or _mactab_feature() == m:
            return cached
    over = CONFIG.get("features") or {}

    def on(**kw):
        return {"on": True, "v": 1, **kw}

    def off(why: str = ""):
        return {"on": False, **({"why": why} if why else {})}

    f = {n: on() for n in ("chat", "terminal", "folders", "upload", "preview")}
    f["update"] = on(rollback=True)   # 更新の後に確かめ、落ちたら前のバージョンに戻す（/api/update/status）
    if apns_mod.direct_ready(CONFIG):
        f["push"] = on(via="apns", test=True, shell_done=_shell_done_secs())
    elif apns_mod.relay_url(CONFIG):
        # 配った Mac: アプリは購入の証明を中継に渡して送る鍵を受け取り、/api/push/apns/register の relay_key でこの Mac に渡す
        f["push"] = on(via="relay", relay=apns_mod.relay_url(CONFIG), mac_id=_install_id(), test=True, shell_done=_shell_done_secs())
    else:
        f["push"] = off("通知の鍵がありません")
    f["mactab"] = _mactab_feature()
    vs = _route_endpoint("/api/voice/status")
    try:
        f["voice"] = on() if vs and vs().get("available") else off("音声入力の部品が入っていません")
    except Exception:
        f["voice"] = off("音声入力の部品が入っていません")
    f["suggest"] = on() if SUGGEST_CFG["enabled"] else off("設定で切ってあります")
    f["claude"] = _claude_state()
    # 許可ダイアログ・画面ロックの解除・再起動・見通しのカードは、配るサーバでは切る（年明け・本人専用。工程表 2 章）。
    # アクセストークンの仕組みより前から使っている Mac（auth.json をサーバが作った = origin "existing"）は、今までどおり出す
    legacy = AUTH.origin == "existing"
    for n in ("progress", "dialogs", "unlock", "restart"):
        f[n] = on() if legacy else off()
    f["cards"] = on(kinds=list(cards_mod.KINDS), actions=list(cards_mod.ACTIONS))
    # 質問の Type something（自由入力）に答える口 POST /api/term/ask-other（iOS 条件 651）
    f["ask_other"] = on(max=ASK_OTHER_MAX)
    pc = _pages_conf()
    if pc["dir"]:
        f["pages"] = on(dir=str(pc["dir"]), url=pc["url"], values=True, **({"serve": True, "choose": True} if pc["serve"] else {}))
    else:
        f["pages"] = {**off("資料のフォルダを選んでいません"), "choose": True}
    # アプリのホームの「変更点」のページ（本人の Mac だけ。配るサーバは config に書かない）
    f["notes"] = on(url=str(CONFIG["notes_url"])) if CONFIG.get("notes_url") else off()
    for n, v in over.items():   # config.json の features で上書き
        if v is False:
            f[n] = off("設定で切ってあります")
        elif v is True and n in ("progress", "dialogs", "unlock", "restart") and not f[n]["on"]:
            f[n] = on()
    value = {"server": SERVER_VERSION, "min_app": CONFIG.get("min_app") or None, "features": f}
    _FEATURES_CACHE.update(at=now, value=value)
    return value


rc_auth.register(app, AUTH, CONFIG, features=_features, accent=PALETTE["accent"])


@app.middleware("http")
async def feature_gate(request, call_next):
    """切ってある機能の口は、外からの要求を 403 で断る（Mac の中のスクリプトは通す）"""
    path = request.url.path
    ctx = request.scope.get("state", {}).get("rc_auth") or {}
    # 使えるかの問い合わせ（…/status の GET）は通す。古いアプリ・PWA は、その返りで使えないことを知る
    passes = (request.method == "GET" and path in FEATURE_STATUS_PATHS) or (request.method == "POST" and path in FEATURE_ALWAYS_POST)
    if not ctx.get("local") and not passes:
        for prefix, name in FEATURE_PATHS:
            if path.startswith(prefix):
                if not _features()["features"].get(name, {}).get("on"):
                    return JSONResponse({"detail": "この Mac では使えない機能です", "code": "feature_off", "feature": name},
                                        status_code=403)
                break
    return await call_next(request)


# ---------- 拡張（コア＋拡張方式） ----------
# extensions/*.py に register(app, config) を定義すると起動時に読み込まれる（APIの追加口）。
# extensions/static/ は /ext/ で配信され、*.js はフロントが自動で読み込む。
# コア本体はこのリポジトリで共通管理し、マシン固有機能は extensions/ に置く（gitignore対象）。

BUILTIN_DIR = BASE / "builtin"   # もとは拡張だった、アプリが使う口（資料の画面など）。拡張と同じ register(app, config) の形


def _load_builtin():
    import importlib.util
    for f in sorted(BUILTIN_DIR.glob("*.py")):
        try:
            spec = importlib.util.spec_from_file_location(f"remotecode_builtin_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.register(app, CONFIG)
            print(f"builtin loaded: {f.name}")
        except Exception as e:
            print(f"builtin {f.name} の読み込みに失敗: {e}")


def _load_extensions():
    import importlib.util
    builtin = {f.name for f in BUILTIN_DIR.glob("*.py")} if BUILTIN_DIR.is_dir() else set()
    for f in sorted(EXT_DIR.glob("*.py")):
        if f.name in builtin:
            print(f"extension {f.name} は builtin に移ったので読みません（extensions/ から消してよい）")
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"remotecode_ext_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "register"):
                mod.register(app, CONFIG)
                print(f"extension loaded: {f.name}")
        except Exception as e:
            print(f"extension {f.name} の読み込みに失敗: {e}")


if BUILTIN_DIR.is_dir():
    _load_builtin()
if EXT_DIR.is_dir():
    _load_extensions()
    if (EXT_DIR / "static").is_dir():
        app.mount("/ext", StaticFiles(directory=EXT_DIR / "static"), name="ext")

if HAS_PWA:
    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
# アクセストークンの照合は一番外側（最後に足したミドルウェアが最初に動く）。HTTP・WebSocket・静的ファイル・拡張の口のすべてにかける。
# ブラウザ用の画面が無ければ、ページを開いたブラウザにアクセストークンを渡さない
app.add_middleware(rc_auth.AuthMiddleware, store=AUTH, pages=rc_auth.PAGE_PATHS if HAS_PWA else frozenset())

if __name__ == "__main__":
    # server.log を際限なく増やさない（rc_log.py）。ポーリングの成功の行は出さず、5MB で server.log.1 に回す。
    # uvicorn.Config がログの設定を作り直すので、絞り込みはその後に付ける
    _uv = uvicorn.Config(app, host="127.0.0.1", port=PORT)
    rc_log.quiet_access_log()
    rc_log.start_rotation(BASE / "server.log")
    # launchd が補助プログラムの標準出力を向けた記録と、更新の記録（install.sh・scripts/update-apply.sh）。1MB を超えたら古い半分を捨てる
    rc_log.start_trimming([BASE / "mactab" / "screen.log", BASE / "mactab" / "inject.log", BASE / "term-relay.out.log", BASE / "update.log"])
    uvicorn.Server(_uv).run()
