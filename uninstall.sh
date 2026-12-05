#!/bin/bash
# uninstall.sh — install.sh で入れた物を外す。フォルダそのものは残す（消すときは --remove-folder）。
#   ./uninstall.sh                  常駐・Tailscale serve・Claude Code の設定に足した物を外す
#   ./uninstall.sh --remove-folder  さらにこのフォルダ（会話の添付・アクセストークン・設定を含む）を消す
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
LA="$HOME/Library/LaunchAgents"
UID_N=$(id -u)
ok()   { printf '\033[32m✓\033[0m %s\n' "$1"; }
warn() { printf '\033[33m!\033[0m %s\n' "$1"; }

echo "== Remote Code をアンインストールします =="
for label in com.remotecode.server com.remotecode.term-relay com.remotecode.mac-control com.remotecode.mac-screen; do
  if [ -f "$LA/$label.plist" ] && grep -q "$DIR/" "$LA/$label.plist"; then
    launchctl bootout "gui/$UID_N/$label" 2>/dev/null
    rm -f "$LA/$label.plist"
    ok "常駐 $label を削除しました"
  fi
done

TAILSCALE="$(command -v tailscale || ls /Applications/Tailscale.app/Contents/MacOS/Tailscale 2>/dev/null)"
if [ -n "$TAILSCALE" ] && [ -f "$DIR/config.json" ]; then
  PORT=$(/usr/bin/python3 -c "import json;print(json.load(open('$DIR/config.json')).get('port',8787))")
  RELAY_PORT=$(/usr/bin/python3 -c "import json;print(json.load(open('$DIR/config.json')).get('term_relay_port',7690))")
  # このフォルダのサーバを指している所だけを外す（ほかのアプリの公開には触らない）
  "$TAILSCALE" serve status --json 2>/dev/null | /usr/bin/python3 -c "
import json, sys
want = {'/': 'http://127.0.0.1:$PORT', '/term': 'http://127.0.0.1:$RELAY_PORT'}
try:
    d = json.load(sys.stdin)
except ValueError:
    d = {}
for host in (d.get('Web') or {}).values():
    for path, h in (host.get('Handlers') or {}).items():
        if want.get(path) == (h.get('Proxy') or '').rstrip('/'):
            print(path)
" | while read -r path; do
    if "$TAILSCALE" serve --bg --set-path "$path" off >/dev/null 2>&1; then
      ok "Tailscale serve の $path の公開を解除しました"
    else
      warn "Tailscale serve の $path の公開を解除できませんでした（tailscale serve status で確認してください）"
    fi
  done
fi

/usr/bin/python3 "$DIR/scripts/claude-settings.py" remove
# フック（質問の控え）が書いた Claude Code の質問の中身。フックを外すと 1 日での掃除も止まるので、ここで消す（2026-12-05 プライバシーポリシーと合わせる）
ASKDIR="$HOME/.claude/state/ask-pending"
if [ -d "$ASKDIR" ]; then
  rm -rf "$ASKDIR" && ok "Claude Code の質問の控え（~/.claude/state/ask-pending）を削除しました"
fi

if [ "${1:-}" = "--remove-folder" ]; then
  case "$DIR" in
    "$HOME"|"$HOME/"|/|"") warn "フォルダ $DIR は削除しません" ;;
    *) rm -rf "$DIR" && ok "フォルダ $DIR を削除しました" ;;
  esac
else
  echo "フォルダ $DIR は残しています（削除するときは ./uninstall.sh --remove-folder）"
fi
echo "Mac タブの補助プログラム（Remote Code 画面・Remote Code 操作）の許可は、システム設定 → プライバシーとセキュリティ の「画面収録とシステムオーディオ録音」と「アクセシビリティ」（macOS 27 は「デバイスの制御とデータへのアクセス」）の一覧から削除できます"
echo "== アンインストールが完了しました =="
