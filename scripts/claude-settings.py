#!/usr/bin/env python3
"""Claude Code の利用者の設定（~/.claude/settings.json）に、Remote Code が要る物を足す・外す（導入・外すスクリプトから呼ぶ）。

  python3 scripts/claude-settings.py apply --min-version 2.1.300   # 足す（前の設定は控えを置く）
  python3 scripts/claude-settings.py remove                         # 足した物だけを外す

足す物:
  - autoUpdatesChannel: "stable"（無い時だけ。もう書いてある値は替えない）
  - minimumVersion（無い時か、今の値が小さい時だけ）
  - PreToolUse のフック: AskUserQuestion の中身を保存する hooks/ask-capture.py（アプリの選択肢のボタンに要る）
何を足したかはサーバのフォルダの .claude-settings-added.json に覚え、remove はそれだけを外す。
管理者の設定（managed settings）は使わない（使う人が自分で替えられなくなるため。工程表 4-3）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SETTINGS = Path(os.environ.get("CLAUDE_SETTINGS", Path.home() / ".claude" / "settings.json"))
ADDED = BASE / ".claude-settings-added.json"
HOOK = BASE / "hooks" / "ask-capture.py"


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:3])


def _load() -> dict:
    if not SETTINGS.exists():
        return {}
    try:
        d = json.loads(SETTINGS.read_text())
    except ValueError as e:
        sys.exit(f"{SETTINGS} が JSON として読めません（直してからもう一度）: {e}")
    if not isinstance(d, dict):
        sys.exit(f"{SETTINGS} の形が違います")
    return d


def _save(d: dict) -> None:
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    if SETTINGS.exists():
        bak = SETTINGS.with_name(f"settings.json.bak-remotecode-{time.strftime('%Y%m%d-%H%M%S')}")
        n = 1
        while bak.exists():
            n += 1
            bak = SETTINGS.with_name(f"settings.json.bak-remotecode-{time.strftime('%Y%m%d-%H%M%S')}-{n}")
        shutil.copy2(SETTINGS, bak)
        print(f"  前の設定の控え: {bak}")
    tmp = SETTINGS.with_name(".settings.json.remotecode.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, SETTINGS)


def _hook_cmd() -> str:
    return f"python3 {HOOK}"


def apply(min_version: str) -> None:
    d = _load()
    added: dict = json.loads(ADDED.read_text()) if ADDED.exists() else {}
    changed = False
    if "autoUpdatesChannel" not in d:
        d["autoUpdatesChannel"] = "stable"
        added["autoUpdatesChannel"] = "stable"
        changed = True
        print("  autoUpdatesChannel: stable（大きな不具合のあるバージョンを飛ばし、少し前のバージョンが届く）")
    elif d["autoUpdatesChannel"] != "stable":
        print(f"  autoUpdatesChannel は {d['autoUpdatesChannel']!r} のままにします（自分で決めた値は替えません）")
    if min_version:
        cur = d.get("minimumVersion")
        if not cur or _ver(cur) < _ver(min_version):
            d["minimumVersion"] = min_version
            added["minimumVersion"] = {"set": min_version, "before": cur}
            changed = True
            print(f"  minimumVersion: {min_version}")
    pre = d.setdefault("hooks", {}).setdefault("PreToolUse", [])
    has = any("ask-capture.py" in (h.get("command") or "")
              for e in pre if isinstance(e, dict) for h in (e.get("hooks") or []) if isinstance(h, dict))
    if not has:
        pre.append({"matcher": "AskUserQuestion", "hooks": [{"type": "command", "command": _hook_cmd()}]})
        added["hook"] = _hook_cmd()
        changed = True
        print("  フック: AskUserQuestion の中身を保存する（アプリの選択肢のボタン）")
    if changed:
        _save(d)
        ADDED.write_text(json.dumps(added, ensure_ascii=False, indent=1))
    else:
        print("  Claude Code の設定は足す物がありません")


def remove() -> None:
    if not ADDED.exists():
        print("  導入のスクリプトが足した Claude Code の設定はありません")
        return
    added = json.loads(ADDED.read_text())
    d = _load()
    if added.get("autoUpdatesChannel") and d.get("autoUpdatesChannel") == added["autoUpdatesChannel"]:
        d.pop("autoUpdatesChannel", None)
    mv = added.get("minimumVersion")
    if mv and d.get("minimumVersion") == mv.get("set"):
        if mv.get("before"):
            d["minimumVersion"] = mv["before"]
        else:
            d.pop("minimumVersion", None)
    if added.get("hook"):
        pre = (d.get("hooks") or {}).get("PreToolUse") or []
        for e in pre:
            if isinstance(e, dict):
                e["hooks"] = [h for h in (e.get("hooks") or []) if not (isinstance(h, dict) and h.get("command") == added["hook"])]
        pre[:] = [e for e in pre if not isinstance(e, dict) or e.get("hooks")]
        if not pre and "hooks" in d:
            d["hooks"].pop("PreToolUse", None)
            if not d["hooks"]:
                d.pop("hooks")
    _save(d)
    ADDED.unlink(missing_ok=True)
    print("  Claude Code の設定から、導入のスクリプトが足した物を外しました")


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply")
    a.add_argument("--min-version", default="")
    sub.add_parser("remove")
    o = ap.parse_args()
    apply(o.min_version) if o.cmd == "apply" else remove()
    return 0


if __name__ == "__main__":
    sys.exit(main())
