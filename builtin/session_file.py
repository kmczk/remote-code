# builtin/session_file.py — 資料の一覧（/api/term/claude-artifacts）に出ているファイルを開く口。
#   GET /api/ext/session-file?session=<tmux名>&path=<一覧の path>[&dl=1]
# コアの /api/session/file は「会話ログの末尾にそのパスの文字列がそのまま出ているか」で許可するため、
# 一覧側が Bash の相対パス（> sel1.txt など）を絶対パスに直したものは文字列が一致せず 403 になる
# （2026-11-08、iOS の資料で .txt が「読めません」）。ここは一覧と同じ判定（_session_artifacts の鍵にあるか）で許可する。
# 関数はコアの読み込み済みモジュールから借りる（もとは拡張。アプリが使うので builtin としてリポジトリに入れた）。
import os, sys
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse


def register(app, config):
    srv = sys.modules.get("__main__")
    if not hasattr(srv, "_session_artifacts"):
        srv = sys.modules.get("server")
    if srv is None or not hasattr(srv, "_session_artifacts") or not hasattr(srv, "_find_session_jsonl"):
        print("builtin session_file: コアの _session_artifacts が見つからないので無効")
        return

    @app.get("/api/ext/session-file")
    def ext_session_file(session: str, path: str, dl: int = 0):
        jsonl = srv._find_session_jsonl(session, "", "", "")
        if path not in srv._session_artifacts(jsonl):
            raise HTTPException(403, "このセッションの資料に無いパスです")
        p = Path(os.path.expanduser(path)).resolve()
        if any(part.startswith(".") for part in (*Path(path).parts, *p.parts)):
            raise HTTPException(403, "隠しファイルは開けません")
        if not p.is_file():
            raise HTTPException(404, "ファイルがありません")
        if p.stat().st_size > 20 * 1024 * 1024:
            raise HTTPException(400, "20MBを超えるファイルは開けません")
        return srv._user_file_response(p, dl)   # HTML・SVG は sandbox でオリジンを切り離す（server.py の _user_file_headers）
