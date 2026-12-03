#!/bin/bash
# term-attach.sh — ttydから起動される端末エントリポイント。
# tmuxは切断保護の裏方エンジン（ユーザーはtmuxを意識しない）。
# 引数: $1=セッション名（英数と-_のみ・省略時main） $2=作業ディレクトリキー（config.jsonのdirs。省略時は先頭）
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export LANG=ja_JP.UTF-8

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG="$APP_DIR/term-attach.log"
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') [$$] $*" >> "$LOG"; }

name="${1:-main}"
if ! [[ "$name" =~ ^[A-Za-z0-9_-]{1,32}$ ]]; then name="main"; fi

# 作業ディレクトリはconfig.jsonのdirs（allowlist）から解決。不正キーは先頭のディレクトリ
dir=$(/usr/bin/python3 - "$APP_DIR/config.json" "${2:-}" <<'PY'
import json, os, sys
try:
    dirs = json.load(open(sys.argv[1])).get("dirs", {})
except Exception:
    dirs = {}
if not dirs:
    dirs = {"home": "~"}
key = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] in dirs else next(iter(dirs))
print(os.path.expanduser(dirs[key]))
PY
)

log "start args=[$1][$2] name=$name dir=$dir"

# 既存セッションがあればアタッチ、なければ作成（-A）。切断してもセッションは生存。
out=$(tmux new-session -A -d -s "$name" -c "$dir" 2>&1); rc=$?
log "new-session rc=$rc${out:+ out=$out}"
if [ $rc -ne 0 ]; then
  echo "tmux new-session failed: $out" >&2
  exit 1
fi

# ステータスバー非表示（狭い画面を広く使う）。~/.tmux.conf のグローバル設定は変えない。
# mouse on は禁止（iOSでタッチがマウスイベントに化けてタップフォーカスが効かなくなり、
# キーボードが出ず入力不能になる。スクロールはキーバーの▲▼ボタンで行う）
tmux set-option -t "$name" mouse off
tmux set-option -t "$name" status off
tmux set-option -t "$name" history-limit 10000

# execにするとattach失敗時の終了コードがログに残せないため、実行後にrcを記録する
tmux attach-session -t "$name" 2>>"$LOG"
rc=$?
log "attach exited rc=$rc"
exit $rc
