"""資料のフォルダとページの値（dist-api.md 7 章の 7-4・7-5、工程表 4-9）。

サーバ（server.py）の口から呼ぶ。標準の Python（3.9）だけで動く形にして、更新の流れでも test_pages.py を流せるようにする。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

MAX_VALUE_BYTES = 64 * 1024

# ページに <script src="/rc-page.js"></script> で読み込ませる。rcPage.get() / rcPage.set(値) でページの値を読み書きする。
# 今のページのパスは location.pathname の /share/ の後ろ（フォルダで開いたときは index.html を足す）
RC_PAGE_JS = r"""(function () {
  var p = decodeURIComponent(location.pathname);
  var i = p.indexOf("/share/");
  var page = i >= 0 ? p.slice(i + 7) : p.replace(/^\/+/, "");
  if (page === "" || page.slice(-1) === "/") page += "index.html";
  var url = "/api/page-values?page=" + encodeURIComponent(page);
  function ok(r) { if (!r.ok) throw new Error("page-values " + r.status); return r.json(); }
  window.rcPage = {
    page: page,
    get: function () { return fetch(url, { credentials: "same-origin", cache: "no-store" }).then(ok).then(function (d) { return d.value; }); },
    set: function (v) {
      return fetch(url, { method: "PUT", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(v) })
        .then(ok).then(function (d) { return d.rev; });
    }
  };
})();
"""


def _hidden(parts) -> bool:
    return any(p.startswith(".") for p in parts)


def choose_dir(home: Path, raw: str) -> Path:
    """アプリから選んだ資料のフォルダを確認する。ホームフォルダの下の、あって隠しでないフォルダだけ。合わなければ ValueError"""
    home = Path(home).resolve()
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("フォルダを指定してください")
    p = Path(os.path.expanduser(raw.strip()))
    if not p.is_absolute():
        p = home / p
    p = p.resolve()
    if p == home:
        raise ValueError("家のフォルダそのものは選べません。中のフォルダを選んでください")
    if home not in p.parents:
        raise ValueError("家のフォルダの下のフォルダだけ選べます")
    if _hidden(p.relative_to(home).parts):
        raise ValueError("隠しフォルダは選べません")
    if not p.is_dir():
        raise ValueError("フォルダがありません")
    return p


def resolve(root: Path, rel: str) -> Path | None:
    """/share/<rel> のファイル。root の外・隠しの名前・無いものは None。フォルダは index.html"""
    root = Path(root).resolve()
    rel = (rel or "").lstrip("/")
    parts = [x for x in rel.split("/") if x not in ("", ".")]
    if ".." in parts or _hidden(parts) or "\x00" in rel:
        return None
    p = (root / Path(*parts)) if parts else root
    try:
        p = p.resolve()
    except OSError:
        return None
    if p != root and root not in p.parents:
        return None   # 別名（シンボリックリンク）で外を指している
    if p.is_dir():
        p = p / "index.html"
    return p if p.is_file() else None


def page_key(rel: str) -> str | None:
    """ページの値の鍵にする相対パス（正規化した物）。合わなければ None"""
    parts = [x for x in (rel or "").lstrip("/").split("/") if x not in ("", ".")]
    if not parts or ".." in parts or _hidden(parts) or "\x00" in rel:
        return None
    return "/".join(parts)


class Values:
    """ページの値（<dir>/<sha1>.json に {"page", "value", "rev", "updated"}）"""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.lock = threading.Lock()

    def _file(self, key: str) -> Path:
        return self.dir / (hashlib.sha1(key.encode()).hexdigest() + ".json")

    def get(self, key: str) -> dict:
        try:
            d = json.loads(self._file(key).read_text())
            return {"page": key, "value": d.get("value"), "rev": int(d.get("rev", 0)), "updated": d.get("updated")}
        except (OSError, ValueError):
            return {"page": key, "value": None, "rev": 0, "updated": None}

    def set(self, key: str, raw: bytes) -> int:
        """本文（JSON）を値にする。大きすぎ・JSON でないときは ValueError"""
        if len(raw) > MAX_VALUE_BYTES:
            raise ValueError(f"値は {MAX_VALUE_BYTES // 1024}KB まで")
        try:
            value = json.loads(raw.decode("utf-8") or "null")
        except (UnicodeDecodeError, ValueError):
            raise ValueError("本文は JSON で送ってください")
        with self.lock:
            rev = self.get(key)["rev"] + 1
            self.dir.mkdir(parents=True, exist_ok=True)
            f = self._file(key)
            tmp = f.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"page": key, "value": value, "rev": rev, "updated": time.time()}, ensure_ascii=False))
            os.replace(tmp, f)
            return rev
