# builtin/session_uploads.py — あるセッションで送った添付（uploads/ のファイル）を会話ログ全体から拾う。
#   GET /api/ext/session-uploads?session=<tmux名>  → {"uploads": [{"name","path","at"}]}（新しい順、同じパスは 1 回）
# アプリは会話ログの末尾 80 件しか受け取らないので、長い会話では古い添付が「送った添付」から消えた
# 本人の発言（type=user）の「- 名前: /…/uploads/…」の行を全部読む。
# ファイルの大きさと更新時刻が変わらなければ前回の結果を返す。消えた添付（90 日より古い物など）は出さない。（もとは拡張。アプリが使うので builtin としてリポジトリに入れた）
import json, re, sys, threading
from pathlib import Path

from fastapi import HTTPException

LINE_RE = re.compile(r"^- (.+?): (/\S*/uploads/\S+)$", re.M)
_cache: dict = {}
_lock = threading.Lock()


def _scan(jsonl: Path) -> list[dict]:
    out: dict[str, dict] = {}
    with open(jsonl, "rb") as fh:
        for raw in fh:
            if b"/uploads/" not in raw or b'"type":"user"' not in raw and b'"type": "user"' not in raw:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if d.get("type") != "user":
                continue
            at = d.get("timestamp", "")
            content = (d.get("message") or {}).get("content")
            texts: list[str] = []
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                        texts.append(item["text"])
            for t in texts:
                for m in LINE_RE.finditer(t):
                    name, path = m.group(1).strip(), m.group(2).strip()
                    out[path] = {"name": name, "path": path, "at": at}
    return sorted(out.values(), key=lambda x: x["at"], reverse=True)


def register(app, config):
    srv = sys.modules.get("__main__")
    if not hasattr(srv, "_find_session_jsonl"):
        srv = sys.modules.get("server")
    if srv is None or not hasattr(srv, "_find_session_jsonl"):
        print("builtin session_uploads: コアの _find_session_jsonl が見つからないので無効")
        return

    @app.get("/api/ext/session-uploads")
    def ext_session_uploads(session: str):
        jsonl = srv._find_session_jsonl(session, "", "", "")
        st = jsonl.stat()
        key = str(jsonl)
        with _lock:
            hit = _cache.get(key)
            hit = hit[2] if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns else None
        if hit is None:
            hit = _scan(jsonl)
            with _lock:
                if len(_cache) >= 32:
                    _cache.clear()
                _cache[key] = (st.st_size, st.st_mtime_ns, hit)
        # 期限・上限で消した添付（rc_log.prune_uploads）は一覧に出さない
        return {"uploads": [x for x in hit if Path(x["path"]).is_file()]}
