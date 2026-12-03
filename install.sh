#!/bin/bash
# install.sh — Remote Code を Mac に入れる。何度実行しても同じ結果になる（入っている物は飛ばす）。
#
#   リポジトリを置いた後:  ./install.sh
#   置く所から:            curl -fsSL https://raw.githubusercontent.com/kmczk/remote-code/main/install.sh | bash
#
# 流れ: 確かめ → 置く → 合言葉 → 常駐（サーバ・ターミナル）→ Mac タブの補助プログラム → Claude Code の設定 → Tailscale → QR
# 外すときは ./uninstall.sh
set -u

REPO_URL="${RC_REPO_URL:-https://github.com/kmczk/remote-code.git}"
RC_DIR_DEFAULT="$HOME/RemoteCode"
# これより古い Claude Code には更新を案内し、settings.json の minimumVersion にも書く（更新でこれより古いバージョンに下げない）。
# stable のチャンネルの今のバージョンより低くしておく（高いと stable で更新できなくなる）。2026-12-01 の stable は 2.1.326
MIN_CLAUDE="${RC_MIN_CLAUDE:-2.1.320}"
LA="$HOME/Library/LaunchAgents"
UID_N=$(id -u)
ok()   { printf '\033[32m✓\033[0m %s\n' "$1"; }
warn() { printf '\033[33m!\033[0m %s\n' "$1"; }
fail() { printf '\033[31m✗\033[0m %s\n' "$1"; exit 1; }
step() { printf '\n\033[1m%s\033[0m\n' "$1"; }

echo "== Remote Code を入れます =="

# ---------- 0. 置き場（curl で流したときは clone してから、そのスクリプトで続ける） ----------
SELF_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
if [ -z "$SELF_DIR" ] || [ ! -f "$SELF_DIR/server.py" ]; then
  DIR="${RC_DIR:-$RC_DIR_DEFAULT}"
  command -v git >/dev/null || fail "git がありません。先に Homebrew を入れてください → https://brew.sh"
  if [ -d "$DIR/.git" ]; then
    git -C "$DIR" pull --ff-only --quiet || fail "$DIR の更新に失敗しました"
  else
    [ -e "$DIR" ] && fail "$DIR がもうあります（Remote Code のフォルダではありません）。RC_DIR=別の場所 で入れ直してください"
    git clone --quiet "$REPO_URL" "$DIR" || fail "$REPO_URL の取得に失敗しました"
  fi
  exec /bin/bash "$DIR/install.sh"
fi
DIR="$SELF_DIR"
ok "置き場: $DIR"

# ---------- 1. 確かめ ----------
step "1. 要る物の確かめ"
[ "$(uname)" = "Darwin" ] || fail "Mac で動かしてください"
BREW="$(command -v brew || ls /opt/homebrew/bin/brew /usr/local/bin/brew 2>/dev/null | head -1)"
[ -n "$BREW" ] || fail "Homebrew が要ります → https://brew.sh の 1 行を流してから、もう一度 ./install.sh"
eval "$("$BREW" shellenv)"
for pkg in tmux uv qrencode; do
  if ! command -v "$pkg" >/dev/null; then
    echo "  → brew install $pkg"
    "$BREW" install --quiet "$pkg" >/dev/null || fail "$pkg を入れられませんでした"
  fi
done
TMUX_BIN="$(command -v tmux)"; UV="$(command -v uv)"; QRENCODE="$(command -v qrencode)"
ok "tmux・uv・qrencode"

CLAUDE="$(command -v claude || ls "$HOME/.local/bin/claude" 2>/dev/null)"
[ -n "$CLAUDE" ] && [ -x "$CLAUDE" ] || fail "Claude Code がありません。https://code.claude.com/docs の手順で入れ、ターミナルで一度 claude を開いてログインしてから、もう一度 ./install.sh"
CLAUDE_VER="$("$CLAUDE" --version 2>/dev/null | awk '{print $1}')"
if [ -n "$CLAUDE_VER" ] && [ "$(printf '%s\n%s\n' "$MIN_CLAUDE" "$CLAUDE_VER" | sort -V | head -1)" != "$MIN_CLAUDE" ]; then
  fail "Claude Code $CLAUDE_VER は古いです（$MIN_CLAUDE 以上が要ります）。ターミナルで claude update を流してから、もう一度 ./install.sh"
fi
if ! /usr/bin/grep -q '"oauthAccount"' "$HOME/.claude.json" 2>/dev/null && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
  warn "Claude Code にログインしていないようです。ターミナルで claude を開いてログインしておいてください"
fi
ok "Claude Code $CLAUDE_VER"

# RC_NO_TAILSCALE=1: Tailscale を使わず、別の道（審査用のデモの一時トンネルなど）で届ける Mac。6・7 の Tailscale と QR の段を飛ばす
NO_TS="${RC_NO_TAILSCALE:-0}"
if [ "$NO_TS" != 1 ]; then
  TAILSCALE="$(command -v tailscale || ls /Applications/Tailscale.app/Contents/MacOS/Tailscale 2>/dev/null)"
  [ -n "$TAILSCALE" ] || fail "Tailscale が要ります → https://tailscale.com/download/mac（App Store から入れた物でも可）。入れてログインしてから、もう一度 ./install.sh"
  "$TAILSCALE" status >/dev/null 2>&1 || fail "Tailscale にログインしていません。メニューバーの Tailscale からログインしてから、もう一度 ./install.sh"
  ok "Tailscale"
else
  warn "Tailscale を使いません（RC_NO_TAILSCALE=1）。iPhone から届く道は別に用意してください"
fi

# ---------- 2. 設定 ----------
step "2. 設定"
if [ ! -f "$DIR/config.json" ]; then
  /usr/bin/python3 - "$DIR" "$TMUX_BIN" "$CLAUDE" <<'PY'
import json, sys
from pathlib import Path
d, tmux, claude = sys.argv[1:4]
c = json.loads(Path(d, "config.example.json").read_text())
c["dirs"] = {"ホーム": "~"}
c["tmux_bin"] = tmux
c["claude_bin"] = claude
c["runnable_jobs"] = []
c["job_names"] = {}
c.pop("push_contact", None)
# 通知は中継（工程表 4-4。Cloudflare Workers）を通す。配る Mac は Apple の鍵を持たない
c["push_relay"] = "https://remotecode-relay.remotecode-relay.workers.dev"
for k in ("apns_key_path", "apns_key_id", "apns_team_id"):
    c[k] = ""
Path(d, "config.json").write_text(json.dumps(c, ensure_ascii=False, indent=2) + "\n")
PY
  ok "config.json を作りました"
else
  ok "config.json はもうあります（そのまま使います）"
fi
PORT=$(/usr/bin/python3 -c "import json;print(json.load(open('$DIR/config.json')).get('port',8787))")
RELAY_PORT=$(/usr/bin/python3 -c "import json;print(json.load(open('$DIR/config.json')).get('term_relay_port',7690))")
chmod +x "$DIR"/scripts/*.sh 2>/dev/null

# ---------- 3. 合言葉 ----------
/usr/bin/python3 "$DIR/scripts/rc-auth.py" init --mode required >/dev/null || fail "合言葉の置き場を作れませんでした"
ok "合言葉（アプリからの要求はすべて照合します）"

# ---------- 4. 常駐 ----------
step "3. 常駐（サーバとターミナル）"
for port in "$PORT" "$RELAY_PORT"; do
  holder=$(lsof -nP -t -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | head -1)
  if [ -n "$holder" ] && ! ps -o command= -p "$holder" | grep -q "$DIR"; then
    fail "ポート $port はほかのアプリ（$(ps -o comm= -p "$holder")）が使っています。config.json の port・term_relay_port を替えてから、もう一度"
  fi
done
mkdir -p "$LA"
plist() {  # $1=label $2=ログ名 $3以降=ProgramArguments
  local label="$1" log="$2"; shift 2
  local args=""
  for a in "$@"; do args="$args<string>$a</string>"; done
  cat > "$LA/$label.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$label</string>
    <key>ProgramArguments</key><array>$args</array>
    <key>WorkingDirectory</key><string>$DIR</string>
    <key>EnvironmentVariables</key><dict>
        <key>LANG</key><string>ja_JP.UTF-8</string>
        <key>PATH</key><string>$(dirname "$UV"):$(dirname "$TMUX_BIN"):$(dirname "$CLAUDE"):/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>$DIR/$log</string>
    <key>StandardErrorPath</key><string>$DIR/$log</string>
</dict>
</plist>
EOF
}
plist com.remotecode.server server.log "$UV" run "$DIR/server.py"
plist com.remotecode.term-relay term-relay.out.log "$UV" run --script "$DIR/term_relay.py" --port "$RELAY_PORT" --prefix ""
for label in com.remotecode.server com.remotecode.term-relay; do
  launchctl bootout "gui/$UID_N/$label" 2>/dev/null
  launchctl bootstrap "gui/$UID_N" "$LA/$label.plist" || fail "$label を起こせませんでした"
done
echo "  起動を待っています（初回は部品の取得で 1 分ほどかかります）"
for i in $(seq 1 120); do
  curl -s -m 2 "http://127.0.0.1:$PORT/api/hello" | grep -q '"remote-code"' && break
  sleep 1
done
curl -s -m 2 "http://127.0.0.1:$PORT/api/hello" | grep -q '"remote-code"' || fail "サーバが起きません（$DIR/server.log を見てください）"
ok "サーバ（127.0.0.1:${PORT}）とターミナル（127.0.0.1:${RELAY_PORT}）"

# ---------- 4b. Mac タブの補助プログラム（工程表 4-11） ----------
# 画面を取る「Remote Code 画面」と、キー・マウスを打つ「Remote Code 操作」。Developer ID で署名・公証した物を helpers/ から起こす。
# 許可（画面収録・アクセシビリティ）はこの 2 つにだけ付ける（サーバ本体には付けない）。Mac タブはアプリで買った人だけ使える
step "4. Mac タブ（画面と操作）"
OS_MAJOR=$(sw_vers -productVersion | cut -d. -f1)
CEXE="$DIR/helpers/Remote Code Control.app/Contents/MacOS/RemoteCodeControl"
SEXE="$DIR/helpers/Remote Code Screen.app/Contents/MacOS/RemoteCodeScreen"
if [ "$OS_MAJOR" -lt 14 ]; then
  warn "macOS $(sw_vers -productVersion) では Mac タブを使えません（macOS 14 以降）。ほかの機能はこのまま使えます"
elif [ ! -x "$CEXE" ] || [ ! -x "$SEXE" ]; then
  warn "Mac タブの補助プログラムが見つかりません（$DIR/helpers）。Mac タブは使えません"
else
  mkdir -p "$DIR/mactab"
  # 画面の幅・コマ数・画質は、アプリで切り替えた値があれば残す
  SARGS="1280 12 0.55"
  if [ -f "$LA/com.remotecode.mac-screen.plist" ]; then
    SARGS=$(/usr/bin/python3 -c "import plistlib,sys;a=plistlib.load(open(sys.argv[1],'rb')).get('ProgramArguments',[]);print(*(a[2:5] if len(a)>=5 else ['1280','12','0.55']))" "$LA/com.remotecode.mac-screen.plist" 2>/dev/null || echo "1280 12 0.55")
  fi
  plist com.remotecode.mac-control mactab/inject.log "$CEXE" "$DIR/mactab/.inject.sock"
  # shellcheck disable=SC2086
  plist com.remotecode.mac-screen mactab/screen.log "$SEXE" "$DIR/mactab" $SARGS
  for label in com.remotecode.mac-control com.remotecode.mac-screen; do
    launchctl bootout "gui/$UID_N/$label" 2>/dev/null
    for _ in 1 2 3 4 5 6 7 8 9 10; do launchctl list "$label" >/dev/null 2>&1 || break; sleep 0.5; done
    launchctl bootstrap "gui/$UID_N" "$LA/$label.plist" || fail "$label を起こせませんでした"
  done
  sleep 2
  TRUSTED=$(curl -s -m 5 "http://127.0.0.1:$PORT/api/ext/mactab/status" | /usr/bin/python3 -c "import json,sys;print(json.load(sys.stdin).get('trusted'))" 2>/dev/null)
  if [ "$TRUSTED" = "True" ]; then
    ok "Remote Code 操作（アクセシビリティは許可済み）"
  else
    # macOS の許可の窓を出す。「システム設定を開く」から「Remote Code 操作」を入れてもらう
    curl -s -m 5 -X POST "http://127.0.0.1:$PORT/api/ext/mactab/prompt" >/dev/null
    warn "「Remote Code 操作」に許可を入れてください。出た窓の「システム設定を開く」から、一覧の「Remote Code 操作」を入れます（一覧の名前は「アクセシビリティ」。macOS 27 は「デバイスの制御とデータへのアクセス」）"
  fi
  # 画面収録の許可の窓は、画面を取ろうとしたときに出る。いま 1 回取ろうとして、窓を出しておく
  for _ in 1 2 3 4 5 6; do touch "$DIR/mactab/.want"; sleep 1; done
  if [ -f "$DIR/mactab/.frame.jpg" ] && [ $(( $(date +%s) - $(stat -f %m "$DIR/mactab/.frame.jpg") )) -lt 10 ]; then
    ok "Remote Code 画面（画面収録は許可済み）"
  else
    warn "「Remote Code 画面」に画面収録を許可してください。出た窓の「システム設定を開く」から、一覧の「Remote Code 画面」を入れます（窓が出ないときは、システム設定 → プライバシーとセキュリティ → 画面収録とシステムオーディオ録音）"
  fi
fi

# ---------- 5. Claude Code の設定 ----------
step "5. Claude Code の設定"
/usr/bin/python3 "$DIR/scripts/claude-settings.py" apply --min-version "$MIN_CLAUDE" || fail "Claude Code の設定に足せませんでした"
ok "Claude Code の設定"

# ---------- 6. Tailscale ----------
if [ "$NO_TS" = 1 ]; then
  cat <<EOF

サーバは http://127.0.0.1:$PORT 、ターミナルは http://127.0.0.1:$RELAY_PORT で動いています（Mac の中だけ）。
iPhone から届く道（/ をサーバ、/term をターミナルへ）と、手で入れる合言葉（python3 "$DIR/scripts/rc-auth.py" fixed）は別に用意してください。

== 入れ終わりました ==
EOF
  exit 0
fi
step "6. Tailscale で iPhone から届くようにする"
SERVE_JSON="$("$TAILSCALE" serve status --json 2>/dev/null)"
CONFLICT=$(/usr/bin/python3 - "$PORT" "$RELAY_PORT" <<PY
import json, sys
port, relay = sys.argv[1:3]
try:
    d = json.loads('''$SERVE_JSON''' or "{}")
except ValueError:
    d = {}
want = {"/": f"http://127.0.0.1:{port}", "/term": f"http://127.0.0.1:{relay}"}
for host in (d.get("Web") or {}).values():
    for path, h in (host.get("Handlers") or {}).items():
        if path in want and h.get("Proxy") and h["Proxy"].rstrip("/") != want[path]:
            print(f"{path} → {h['Proxy']}")
PY
)
[ -z "$CONFLICT" ] || fail "Tailscale serve の $CONFLICT がもう使われています。外してよいか確かめてから、もう一度 ./install.sh"
"$TAILSCALE" serve --bg "http://127.0.0.1:$PORT" >/dev/null || fail "tailscale serve に失敗しました"
"$TAILSCALE" serve --bg --set-path /term "http://127.0.0.1:$RELAY_PORT" >/dev/null || fail "tailscale serve /term に失敗しました"
URL=$("$TAILSCALE" status --json | /usr/bin/python3 -c "import json,sys;print('https://'+json.load(sys.stdin)['Self']['DNSName'].rstrip('.'))")
ok "Tailscale の中だけに公開: $URL"

# ---------- 7. 確かめ ----------
code=$(curl -s -o /dev/null -w '%{http_code}' -m 10 "$URL/api/hello")
[ "$code" = "200" ] && ok "Tailscale 越しに届きます" || warn "Tailscale 越しの確かめが $code でした（少し待ってからアプリでつないでみてください）"

# ---------- 8. QR ----------
step "7. iPhone のアプリでつなぐ"
PAIR=$(/usr/bin/python3 "$DIR/scripts/rc-auth.py" pair --json) || fail "QR を作れませんでした"
QR=$(echo "$PAIR" | /usr/bin/python3 -c "import json,sys;print(json.load(sys.stdin)['qr'])")
KEY=$(echo "$PAIR" | /usr/bin/python3 -c "import json,sys;print(json.load(sys.stdin)['key'])")
EXP=$(echo "$PAIR" | /usr/bin/python3 -c "import json,sys;print(json.load(sys.stdin)['expires_at'][:16].replace('T',' '))")
"$QRENCODE" -t ANSIUTF8 -m 2 "$QR"
"$QRENCODE" -o "$DIR/.pair-qr.png" -s 10 -m 2 "$QR" && open "$DIR/.pair-qr.png" 2>/dev/null
cat <<EOF

iPhone で Remote Code のアプリを開き、「QR を読む」でこの QR を読んでください。
読めないときは、アプリの「手で入れる」に次の 2 つを入れます。
  接続先: $URL
  合言葉: $KEY
この QR と合言葉は $EXP まで、1 回だけ使えます。もう一度出すには:
  python3 "$DIR/scripts/rc-auth.py" pair

== 入れ終わりました ==
EOF
