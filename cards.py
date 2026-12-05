"""カードの口（dist-api.md 7 章、工程表 4-9）の形の確かめ・置き場・コマンドの登録。

サーバ（server.py）の口から呼ぶ。FastAPI を使わず標準の Python（3.9）だけで動く形にして、
更新の流れ（scripts/update-apply.sh の tests_ok、/usr/bin/python3）でも test_cards.py を流せるようにする。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
KINDS = ("progress", "checklist", "list", "links")
ACTIONS = ("open", "ask", "run", "session")
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")   # tmux のセッションの名前（server.py の SESSION_RE と同じ）
OPEN_SCHEMES = ("https:", "http:", "mailto:", "sms:", "tel:", "line:")
MAX_CARDS = 20
MAX_CARD_BYTES = 16 * 1024
MAX_TEXT = 200
MAX_TITLE = 80
MAX_LABEL = 20
MAX_ASK = 2000
MAX_ITEMS = {"progress": 20, "checklist": 50, "list": 50, "links": 20}
STEP_STATES = ("done", "running", "pending")
RUN_TIMEOUT = 60
RUN_TIMEOUT_MAX = 600
RUN_OUT = 2000


class CardError(ValueError):
    """形が合わない（400）。文はそのまま detail に出す"""


def _text(v, where: str, limit: int, required: bool = True) -> str | None:
    if v is None and not required:
        return None
    if not isinstance(v, str) or (required and not v.strip()):
        raise CardError(f"{where} は文字で書く")
    if len(v) > limit:
        raise CardError(f"{where} は {limit} 字まで（{len(v)} 字）")
    return v


def _button(b, i: int) -> dict:
    where = f"buttons[{i}]"
    if not isinstance(b, dict):
        raise CardError(f"{where} の形が合わない")
    action = b.get("action")
    if action not in ACTIONS:
        raise CardError(f"{where}.action は {' / '.join(ACTIONS)} のどれか")
    out = {"label": _text(b.get("label"), f"{where}.label", MAX_LABEL), "action": action}
    if action == "open":
        url = _text(b.get("url"), f"{where}.url", 4000)
        if not url.lower().startswith(OPEN_SCHEMES):
            raise CardError(f"{where}.url は {' / '.join(s.rstrip(':') for s in OPEN_SCHEMES)} のどれか")
        out["url"] = url
    elif action == "ask":
        out["text"] = _text(b.get("text"), f"{where}.text", MAX_ASK)
    elif action == "session":
        # 同じ Mac の別のセッションを、通知を押したときと同じ道でアプリに開く（home の会話が要件を
        # プロジェクトのセッションに渡したとき、渡した先を開くボタン）。その名前のセッションが無ければ、アプリは開かずに知らせを出す
        name = b.get("session")
        if not isinstance(name, str) or not SESSION_RE.match(name):
            raise CardError(f"{where}.session は会話（tmux のセッション）の名前。英数・-・_ の 32 字まで")
        out["session"] = name
    else:
        cmd = b.get("command")
        if not isinstance(cmd, str) or not NAME_RE.match(cmd):
            raise CardError(f"{where}.command は英数・-・_ の 40 字まで")
        out["command"] = cmd
    return out


def validate(card) -> dict:
    """置くカードの形を確認し、決まった欄だけの形にして返す。合わなければ CardError"""
    if not isinstance(card, dict):
        raise CardError("card は {…} の形で書く")
    if len(json.dumps(card, ensure_ascii=False).encode()) > MAX_CARD_BYTES:
        raise CardError(f"カードは 1 枚 {MAX_CARD_BYTES // 1024}KB まで")
    kind = card.get("kind")
    if kind not in KINDS:
        raise CardError(f"kind は {' / '.join(KINDS)} のどれか")
    out: dict = {"kind": kind}
    if card.get("title") is not None:
        out["title"] = _text(card.get("title"), "title", MAX_TITLE)
    ttl = card.get("ttl")
    if ttl is not None:
        if not isinstance(ttl, (int, float)) or isinstance(ttl, bool) or ttl <= 0:
            raise CardError("ttl は 1 以上の秒")
        out["ttl"] = float(ttl)
    items = card.get("steps" if kind == "progress" else "items")
    key = "steps" if kind == "progress" else "items"
    if not isinstance(items, list):
        raise CardError(f"{key} は […] の形で書く")
    if len(items) > MAX_ITEMS[kind]:
        raise CardError(f"{key} は {MAX_ITEMS[kind]} 個まで（{len(items)} 個）")
    norm = []
    seen = set()
    for i, it in enumerate(items):
        where = f"{key}[{i}]"
        if not isinstance(it, dict):
            raise CardError(f"{where} の形が合わない")
        if kind == "progress":
            st = it.get("state")
            if st not in STEP_STATES:
                raise CardError(f"{where}.state は {' / '.join(STEP_STATES)} のどれか")
            s = {"name": _text(it.get("name"), f"{where}.name", MAX_TEXT), "state": st}
            for n in ("done", "total"):
                v = it.get(n)
                if v is not None:
                    if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                        raise CardError(f"{where}.{n} は 0 以上の整数")
                    s[n] = v
            norm.append(s)
        elif kind == "checklist":
            iid = it.get("id")
            if not isinstance(iid, str) or not NAME_RE.match(iid):
                raise CardError(f"{where}.id は英数・-・_ の 40 字まで")
            if iid in seen:
                raise CardError(f"{where}.id「{iid}」が重なっている")
            seen.add(iid)
            if not isinstance(it.get("checked"), bool):
                raise CardError(f"{where}.checked は true か false")
            norm.append({"id": iid, "text": _text(it.get("text"), f"{where}.text", MAX_TEXT), "checked": it["checked"]})
        elif kind == "list":
            norm.append({"text": _text(it.get("text"), f"{where}.text", MAX_TEXT)})
        else:
            url = _text(it.get("url"), f"{where}.url", 4000)
            if not url.lower().startswith(("https:", "http:")):
                raise CardError(f"{where}.url は https か http")
            norm.append({"text": _text(it.get("text"), f"{where}.text", MAX_TEXT), "url": url})
    out[key] = norm
    if kind == "progress" and card.get("finish") is not None:
        f = card.get("finish")
        if not isinstance(f, (int, float)) or isinstance(f, bool):
            raise CardError("finish は epoch 秒")
        out["finish"] = float(f)
    btns = card.get("buttons")
    if btns is not None:
        if not isinstance(btns, list) or len(btns) > 3:
            raise CardError("buttons は 3 つまで")
        out["buttons"] = [_button(b, i) for i, b in enumerate(btns)]
    return out


class Store:
    """セッションごとのカード（<dir>/<セッション>.json）。読み書きは 1 つの鍵で順に行う"""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.lock = threading.RLock()
        self._mem: dict = {}

    def _file(self, session: str) -> Path:
        return self.dir / f"{session}.json"

    def _load(self, session: str) -> dict:
        if session not in self._mem:
            try:
                d = json.loads(self._file(session).read_text())
                if not isinstance(d.get("cards"), list):
                    raise ValueError
            except (OSError, ValueError):
                d = {"rev": 0, "cards": []}
            self._mem[session] = d
        return self._mem[session]

    def _save(self, session: str, d: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self._file(session).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1))
        os.replace(tmp, self._file(session))

    @staticmethod
    def _alive(c: dict, now: float) -> bool:
        return not c.get("ttl") or now - c.get("updated", 0) < c["ttl"]

    def put(self, session: str, cid: str, card) -> int:
        """置く（同じ id は置き換える）。card が None なら消す。返りは rev"""
        if not NAME_RE.match(cid or ""):
            raise CardError("id は英数・-・_ の 40 字まで")
        norm = validate(card) if card is not None else None
        with self.lock:
            d = self._load(session)
            now = time.time()
            cards = [c for c in d["cards"] if self._alive(c, now)]
            idx = next((i for i, c in enumerate(cards) if c["id"] == cid), None)
            if norm is None:
                if idx is not None:
                    cards.pop(idx)
            else:
                rec = {"id": cid, **norm, "updated": now}
                if idx is None:
                    if len(cards) >= MAX_CARDS:
                        raise CardError(f"1 つの会話のカードは {MAX_CARDS} 枚まで")
                    cards.append(rec)
                else:
                    cards[idx] = rec
            d["cards"] = cards
            d["rev"] = int(d.get("rev", 0)) + 1
            self._save(session, d)
            return d["rev"]

    def get(self, session: str) -> dict:
        with self.lock:
            d = self._load(session)
            now = time.time()
            return {"rev": int(d.get("rev", 0)), "cards": [dict(c) for c in d["cards"] if self._alive(c, now)]}

    def rev(self, session: str) -> int:
        with self.lock:
            return int(self._load(session).get("rev", 0))

    def find(self, session: str, cid: str) -> dict | None:
        return next((c for c in self.get(session)["cards"] if c["id"] == cid), None)

    def check(self, session: str, cid: str, item: str, checked: bool) -> int:
        """チェックを付ける・外す。無いカード・項目は KeyError、checklist でなければ CardError"""
        with self.lock:
            d = self._load(session)
            now = time.time()
            c = next((c for c in d["cards"] if c["id"] == cid and self._alive(c, now)), None)
            if c is None:
                raise KeyError("カードがありません")
            if c["kind"] != "checklist":
                raise CardError("チェックできるのは checklist のカードだけ")
            it = next((x for x in c["items"] if x["id"] == item), None)
            if it is None:
                raise KeyError("項目がありません")
            it["checked"] = bool(checked)
            c["checked_at"] = now
            d["rev"] = int(d.get("rev", 0)) + 1
            self._save(session, d)
            return d["rev"]


def load_commands(path: Path) -> dict:
    """Mac で登録したコマンド（card-commands.json）。形の合わない行は使わない"""
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    if not isinstance(raw, dict):
        return out
    for name, v in raw.items():
        if not NAME_RE.match(str(name)) or not isinstance(v, dict):
            continue
        argv = v.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            continue
        t = v.get("timeout", RUN_TIMEOUT)
        t = RUN_TIMEOUT if not isinstance(t, (int, float)) or isinstance(t, bool) or t <= 0 else min(float(t), RUN_TIMEOUT_MAX)
        out[name] = {"argv": [os.path.expanduser(a) if i == 0 else a for i, a in enumerate(argv)], "timeout": t}
    return out


def run_command(spec: dict, env_extra: dict, cwd: Path) -> dict:
    """登録したコマンドを 1 回動かす。標準入力は無し、出力は最後の RUN_OUT 字"""
    env = dict(os.environ)
    env.update(env_extra)
    try:
        r = subprocess.run(spec["argv"], cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=spec["timeout"])
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": None, "error": f"時間切れ（{int(spec['timeout'])} 秒）"}
    except OSError as e:
        return {"ok": False, "code": None, "error": f"動かせません: {e.strerror or e}"}
    out = r.stdout.decode("utf-8", "replace")[-RUN_OUT:]
    return {"ok": r.returncode == 0, "code": r.returncode, "out": out}
