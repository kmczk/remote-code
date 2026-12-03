# builtin/session_links.py — あるセッションで Claude が提示したリンク（http/https）を会話ログ全体から拾う。
#   GET /api/ext/session-links?session=<tmux名>  → {"links": [{"url","kind","at"}]}（新しい順、同じ URL は 1 回）
# kind: share（この Mac の共有ページ /share/）、preview（/preview/）、image（画像の拡張子）、external（それ以外）
# ファイルの大きさと更新時刻が変わらなければ前回の結果を返す
import json, re, sys, threading
from pathlib import Path

URL_RE = re.compile(r"https?://[^\s<>\"'）」』】\]\)]+")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
_cache: dict = {}
_lock = threading.Lock()


def _kind(url: str) -> str:
    low = url.lower().split("?")[0]
    if "/share/" in low:
        return "share"
    if "/preview/" in low:
        return "preview"
    if low.endswith(IMAGE_EXT):
        return "image"
    return "external"


def _scan(jsonl: Path) -> list[dict]:
    out: dict[str, dict] = {}
    with open(jsonl, "rb") as fh:
        for raw in fh:
            if b"http" not in raw or b'"type":"assistant"' not in raw and b'"type": "assistant"' not in raw:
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
                if not isinstance(item, dict) or item.get("type") != "text":
                    continue
                for m in URL_RE.finditer(item.get("text") or ""):
                    u = m.group(0).rstrip(".,;:。、")
                    if u.startswith("http://127.0.0.1") or u.startswith("http://localhost"):
                        continue
                    out[u] = {"url": u, "kind": _kind(u), "at": at}
    return sorted(out.values(), key=lambda x: x["at"], reverse=True)


def register(app, config):
    srv = sys.modules.get("__main__")
    if not hasattr(srv, "_find_session_jsonl"):
        srv = sys.modules.get("server")
    if srv is None or not hasattr(srv, "_find_session_jsonl"):
        print("builtin session_links: コアの _find_session_jsonl が見つからないので無効")
        return

    @app.get("/api/ext/session-links")
    def ext_session_links(session: str, limit: int = 100):
        jsonl = srv._find_session_jsonl(session, "", "", "")
        st = jsonl.stat()
        key = str(jsonl)
        with _lock:
            hit = _cache.get(key)
            if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
                return {"links": hit[2][:limit]}
        items = _scan(jsonl)
        with _lock:
            if len(_cache) >= 32:
                _cache.clear()
            _cache[key] = (st.st_size, st.st_mtime_ns, items)
        return {"links": items[:limit]}
