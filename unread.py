"""未読の会話（アプリのアイコンの数字。Remote Code iOS の合格条件 331）。


- 通知を送った会話を未読に足す（push_send の url の open=term:<会話>）
- どの端末であれ、その会話のログ（/api/term/claude-log）を読んだら未読から外す
- 数は、いま動いている会話のうち未読のものだけ（閉じた会話は数えない）
記録は小さな JSON（会話の名前 → 通知した時刻）。変わったときだけ書く。server.py の _JSON_LOCK の中で呼ぶ
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

_OPEN = re.compile(r"open=term:([^&#]+)")


def session_of(url: str) -> str:
    m = _OPEN.search(url or "")
    return m.group(1) if m else ""


def load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in d.items() if isinstance(k, str) and isinstance(v, (int, float))} if isinstance(d, dict) else {}


def save(path: Path, d: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False))
    tmp.replace(path)


def mark_notified(path: Path, session: str, now: float | None = None) -> dict:
    """通知を送った会話を未読にする。返りは新しい記録"""
    d = load(path)
    if session:
        d[session] = time.time() if now is None else now
        save(path, d)
    return d


def mark_viewed(path: Path, session: str) -> bool:
    """会話のログを読んだら未読から外す。外したら True（書いたとき）"""
    d = load(path)
    if session in d:
        del d[session]
        save(path, d)
        return True
    return False


def count(d: dict, live: set[str] | None) -> tuple[int, list[str]]:
    """未読の数と名前。live（いま動いている会話の名前）が None なら絞らない"""
    names = sorted(n for n in d if live is None or n in live)
    return len(names), names
