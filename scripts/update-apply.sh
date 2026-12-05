#!/bin/bash
# update-apply.sh — サーバの更新を取り込み、再起動して確かめ、落ちたら前のコミットに戻す（工程表 4-5）。
# サーバ（/api/update/apply）が、自分の外のプロセスとして起こす。サーバの再起動をまたいで動き続ける。
#
#   scripts/update-apply.sh [--dry-run]
#
# 流れ: 前のコミットを覚える → git pull --ff-only（取り元はブランチの upstream）→ 構文と試験 → サーバとターミナルの中継を
#       再起動 → 新しいコミットで /api/hello と /api/features が返るか → 返らなければ前のコミットに戻して再起動
# 結果は .update-state.json（/api/update/status が返す）と update.log に書く。
# config.json・extensions/・uploads/ などの git の外の物は触らない（git pull は追跡しているファイルだけを替える）。
set -u
DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DIR"
STATE="$DIR/.update-state.json"
LOG="$DIR/update.log"
LOCK="$DIR/.update.lock"
DRY="${1:-}"
PORT=$(/usr/bin/python3 -c "import json;print(json.load(open('config.json')).get('port',8787))" 2>/dev/null || echo 8787)

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
state() {  # $1=state $2=detail
  /usr/bin/python3 - "$STATE" "$1" "$2" "${FROM:-}" "${TO:-}" <<'PY'
import json, sys, time, os
path, st, detail, frm, to = sys.argv[1:6]
d = {"state": st, "detail": detail, "from": frm, "to": to, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
tmp = path + ".tmp"
open(tmp, "w").write(json.dumps(d, ensure_ascii=False))
os.replace(tmp, path)
PY
  log "$1 $2"
}

# 同時に 2 つ動かさない
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -mmin +15 2>/dev/null)" ]; then rm -rf "$LOCK"; mkdir "$LOCK" || exit 1
  else echo "更新を実行中です"; exit 75; fi
fi
trap 'rm -rf "$LOCK"' EXIT

server_label() {  # このフォルダの server.py を動かしている LaunchAgent（scripts/restart.sh と同じ見つけ方）
  basename "$(grep -l "$DIR/server.py" "$HOME"/Library/LaunchAgents/*.plist 2>/dev/null | head -1)" .plist
}
relay_label() {
  basename "$(grep -l "$DIR/term_relay.py" "$HOME"/Library/LaunchAgents/*.plist 2>/dev/null | head -1)" .plist
}
restart_all() {
  local s r h
  s=$(server_label); r=$(relay_label)
  [ -n "$s" ] && launchctl kickstart -k "gui/$(id -u)/$s"
  [ -n "$r" ] && launchctl kickstart -k "gui/$(id -u)/$r"
  # Mac タブの補助プログラム（このフォルダの helpers/ を起こしている物だけ。本人の Mac の extensions/mactab の物には触らない）。
  # 同じ Developer ID と識別子なので、新しい物に替わっても画面収録・アクセシビリティの許可はそのまま
  for h in $(grep -l "$DIR/helpers/" "$HOME"/Library/LaunchAgents/*.plist 2>/dev/null); do
    launchctl kickstart -k "gui/$(id -u)/$(basename "$h" .plist)"
  done
}
check_new() {  # $1=期待するコミット（短い形）。サーバが新しいコミットで起き、口が返るか（最大 120 秒）
  local want="$1" i
  for i in $(seq 1 120); do
    if curl -s -m 3 "http://127.0.0.1:$PORT/api/features" 2>/dev/null | /usr/bin/python3 -c "
import json, sys
d = json.load(sys.stdin)
sys.exit(0 if d.get('server', {}).get('commit') == sys.argv[1] and d.get('features') else 1)" "$want" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}
tests_ok() {
  local f
  for f in server.py rc_auth.py rc_log.py apns.py cards.py pages.py builtin/*.py; do /usr/bin/python3 -m py_compile "$f" || return 1; done
  for f in test_auth.py test_suggest.py test_apns_relay.py test_mactab.py test_cards.py test_pages.py test_rc_log.py test_netdiag.py; do
    [ -f "$f" ] && { /usr/bin/python3 "$f" >/dev/null 2>&1 || { log "テストが落ちる: $f"; return 1; }; }
  done
  return 0
}

UP=$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null)
[ -n "$UP" ] || { state failed "更新元のブランチ（upstream）がありません"; exit 1; }
FROM=$(git rev-parse --short HEAD)
TO=""
state running "取り込み中"
git fetch --quiet 2>>"$LOG" || { state failed "更新元に接続できません"; exit 1; }
TO=$(git rev-parse --short "$UP")
if [ "$FROM" = "$TO" ]; then state done "最新です"; exit 0; fi
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  state failed "このフォルダの管理しているファイルが手で変更してあるため、更新しません"; exit 1
fi
if [ "$DRY" = "--dry-run" ]; then state done "試し: $FROM → $TO を取り込めます"; exit 0; fi
git merge --ff-only --quiet "$UP" 2>>"$LOG" || { state failed "取り込めませんでした（fast-forward できません）"; exit 1; }
TO=$(git rev-parse --short HEAD)

if tests_ok; then
  state running "再起動して確認中"
  restart_all
  if check_new "$TO"; then
    state done "$FROM → $TO に更新しました"
    exit 0
  fi
  REASON="新しいサーバーが起きませんでした"
else
  REASON="新しい中身のテストが落ちました"
fi

# 戻す
log "戻します: $REASON"
git reset --hard --quiet "$FROM" 2>>"$LOG"
restart_all
if check_new "$FROM"; then
  state rolled_back "${REASON}。前のバージョン（${FROM}）に戻しました"
else
  state failed "${REASON}。前のバージョン（${FROM}）に戻しましたが、サーバーが起きません（server.log を見てください）"
fi
exit 1
