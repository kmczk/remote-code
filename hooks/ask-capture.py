#!/usr/bin/env python3
"""AskUserQuestion の中身（選択肢の preview を含む）を、ダイアログが開く前に保存する（Claude Code の PreToolUse フック）。

Remote Code のサーバは、ダイアログを開いている間の問いを tmux の画面から組み立てる
（Claude Code は答えが決まるまで tool_use を JSONL に書かない）。画面の preview は
折り返しで切れていて読み戻せないので、サーバはここで保存した中身から preview を足す
（server.py の _ask_add_saved）。

置き場: ~/.claude/state/ask-pending/<session_id>.json（{"at": 時刻, "questions": tool_input.questions}）。
1 日より前のものは消す。何も出力せず、どんなときも 0 で終わる（道具の実行を止めない）。
"""
import json
import os
import re
import sys
import time
from pathlib import Path

DIR = Path.home() / ".claude" / "state" / "ask-pending"


def main() -> None:
    o = json.load(sys.stdin)
    if o.get("tool_name") != "AskUserQuestion":
        return
    sid = o.get("session_id") or ""
    if not re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", sid):
        return
    qs = (o.get("tool_input") or {}).get("questions") or []
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = DIR / f".{sid}.tmp"
    tmp.write_text(json.dumps({"at": time.time(), "questions": qs}, ensure_ascii=False))
    os.replace(tmp, DIR / f"{sid}.json")
    for f in DIR.glob("*.json"):
        if time.time() - f.stat().st_mtime > 86400:
            f.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
