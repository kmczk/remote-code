# builtin/share_origins.py — 資料のページ（config の pages.dir の下の HTML・PDF）を、どのセッション（エージェント）がいつ書いたか。
#   GET /api/ext/share-origins  → {"origins": {"<share 直下の名前>": {"session","title","at"}}, "scanning": bool}
# 会話ログ（JSONL）の assistant の tool_use（Bash の command、Write の file_path など）に出る share 配下のパスを拾う。
# コアの _session_artifacts は「>」「tee」の書き込みしか見ず、資料は cp で置くことが多くて 4 件しか拾えなかった（レビュー 11）ので、
# ここでは share のパスの文字列が出た tool_use を全部数える。直近 60 日の JSONL（約 2GB）を見るため、ファイルごとの結果を
# サーバのフォルダの .share-origins.json に覚え、変わったファイルだけ読み直す（初回は数十秒、裏で走る）。（もとは拡張。アプリが使うので builtin としてリポジトリに入れた）
import json, os, re, sys, threading, time
from pathlib import Path

CACHE_FILE = Path(__file__).resolve().parent.parent / ".share-origins.json"
# 探す印（pages.dir を家のフォルダからの相対にした物。例 "Documents/pages/"）。register で決まる
_marker = {"text": "", "bytes": b"", "re": None}


def _set_marker(pages_dir: str) -> bool:
    if not pages_dir:
        return False
    d = Path(os.path.expanduser(pages_dir)).resolve()
    try:
        rel = str(d.relative_to(Path.home()))   # ~/… と家のフォルダの絶対パスの両方に当たるよう、家からの相対で探す
    except ValueError:
        rel = str(d).lstrip("/")
    text = rel.rstrip("/") + "/"
    _marker.update(text=text, bytes=text.encode(),
                   re=re.compile(re.escape(text) + r"([^\s\"'`<>|;&()\\/]+)"))
    return True
_state = {"origins": {}, "scanning": False, "at": 0.0}
_lock = threading.Lock()


def _scan_file(f: Path) -> dict:
    """1 つの JSONL から {名前: 最終時刻} を拾う。マーカーを含む行だけ JSON として読む"""
    out: dict = {}
    try:
        with open(f, "rb") as fh:
            for raw in fh:
                if _marker["bytes"] not in raw or b'"tool_use"' not in raw:
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if d.get("type") != "assistant":
                    continue
                at = d.get("timestamp", "")
                content = (d.get("message") or {}).get("content")
                if not isinstance(content, list):
                    continue
                for item in content:
                    if not isinstance(item, dict) or item.get("type") != "tool_use":
                        continue
                    inp = item.get("input") or {}
                    for v in inp.values():
                        if not isinstance(v, str):
                            continue
                        for m in _marker["re"].finditer(v):
                            name = m.group(1)
                            # 「作成」なので最初に出た時刻を取る（最後にすると、あとで読んだだけのセッションの時刻になり、資料の更新日時より後になって矛盾した。レビュー 12）
                            if name and (name not in out or at < out[name]):
                                out[name] = at
    except OSError:
        pass
    return out


def register(app, config):
    srv = sys.modules.get("__main__")
    if not hasattr(srv, "_term_claude_sessions"):
        srv = sys.modules.get("server")
    need = ("_term_claude_sessions", "_archive_files", "_jsonl_title")
    if srv is None or not all(hasattr(srv, n) for n in need):
        print("builtin share_origins: コアの関数が見つからないので無効")
        return
    if not _set_marker((config.get("pages") or {}).get("dir", "")):
        # 資料の置き場が無い Mac では、空の一覧を返す（アプリは書き手の札を出さないだけ）
        @app.get("/api/ext/share-origins")
        def ext_share_origins_none():
            return {"origins": {}, "scanning": False}
        return

    def _load_cache() -> dict:
        try:
            return json.loads(CACHE_FILE.read_text())
        except Exception:
            return {}

    def _scan():
        cache = _load_cache()      # {jsonl path: {"size","mtime","found":{name: at}}}
        cutoff = time.time() - 60 * 86400
        live = {}
        try:
            for s in srv._term_claude_sessions():
                if s.get("jsonl"):
                    live[str(s["jsonl"])] = (s["name"], s.get("title") or "")
        except Exception:
            pass
        files: list[tuple[str, Path]] = []
        try:
            files = [(k, f) for k, f in srv._archive_files()]
        except Exception:
            pass
        for p in live:
            if not any(str(f) == p for _, f in files):
                files.append(("", Path(p)))
        out: dict = {}
        new_cache: dict = {}
        for key, f in files:
            try:
                st = f.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff:
                continue
            ent = cache.get(str(f))
            if ent and ent.get("size") == st.st_size and ent.get("mtime") == st.st_mtime:
                found = ent.get("found") or {}
            else:
                found = _scan_file(f)
            new_cache[str(f)] = {"size": st.st_size, "mtime": st.st_mtime, "found": found}
            if not found:
                continue
            if str(f) in live:
                label, title = live[str(f)]
            else:
                label = f"{key}:{f.stem[:8]}" if key else f.stem[:8]
                try:
                    title = srv._jsonl_title(f)
                except Exception:
                    title = ""
            for name, at in found.items():
                prev = out.get(name)
                if prev is None or (at or "") < (prev.get("at") or ""):
                    out[name] = {"session": label, "title": title, "at": at}
        try:
            CACHE_FILE.write_text(json.dumps(new_cache))
        except OSError:
            pass
        with _lock:
            _state["origins"] = out
            _state["scanning"] = False
            _state["at"] = time.time()

    @app.get("/api/ext/share-origins")
    def ext_share_origins():
        with _lock:
            stale = time.time() - _state["at"] > 600
            if stale and not _state["scanning"]:
                _state["scanning"] = True
                threading.Thread(target=_scan, daemon=True).start()
            return {"origins": dict(_state["origins"]), "scanning": _state["scanning"]}

    # 起動時に裏で 1 回集めておく（初回の問い合わせで空を返さないため）
    _state["scanning"] = True
    threading.Thread(target=_scan, daemon=True).start()
