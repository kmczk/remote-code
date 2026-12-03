"""Claude Code CLIの利用上限（リミット）表示を、tmuxペインのテキストから検知する。

Remote Code / officeAI 共通のコア。文言はCLI本体（2.1.226）が組み立てている
箇所を読んで実測で列挙した。ペインに出るのは概ね次の3種類:

  到達  You've hit your {session|weekly|Opus|Sonnet|Fable 5|usage credit|
        monthly spend|individual spend|org's monthly usage|…} limit · resets …
        You're out of usage credits / Your org is out of usage /
        Your seat type doesn't include usage credits /
        Your usage allocation has been disabled … / Credit balance too low …
  接近  Approaching {…} limit · resets … / You're close to your usage limit /
        You've used NN% of your weekly limit · resets …
  案内  /usage-credits to adjust your monthly spend limit. /
        Run /usage-credits to manage your limit and keep using Fable 5 … /
        /model to switch models. / /upgrade to keep using Claude Code /
        try /model sonnet · ~2x runway

会話本文からの選択肢チップは誤検知に苦労した経緯があるため、ここは総称語に
反応させない。「limit」「上限」単体では絶対に立たず、上の言い回しに一致した
行だけを上限とみなす。案内（=その後の選択肢）も、上限行の直後の数行からしか
拾わない（入力欄に打ちかけの /model 等を選択肢に混ぜないため）。

意図して検知しないもの:
  - 429 rate_limit（This request would exceed your account's rate limit）。
    CLI自身が「Server is temporarily limiting requests (not your usage limit)」と
    区別している一時的な混雑で、利用枠の到達ではない
  - Context limit reached（/compact or /clear）。会話の長さの上限で別物
"""

import re

# ペインの罫線・行頭記号。本文と一緒に拾ってしまうので落としてから判定する
_BOX_RE = re.compile(r"[│╭╮╰╯─┃═║⏺⎿•]")
_AP = r"['’]"          # 「You've」の ' は直線と曲線の両方が出る

# 上限の名前。CLIの内部表（five_hour→session limit 等）と、spend系の文言に対応。
# ここを総称語に広げない（"read limit" 等の別物を巻き込むため）
_LABELS = "|".join([
    "session limit", "weekly limit", "monthly limit",
    "Opus limit", "Sonnet limit", "Haiku limit", "Fable 5 limit", "fast limit",
    "usage credit limit", "usage limit",
    rf"(?:individual |org{_AP}s )?monthly spend limit",
    rf"(?:individual |org{_AP}s )?monthly usage limit",
    "individual spend limit", "individual usage limit",
    "spend limit",
])

# 到達（作業が止まっている）。「You've hit your …」だけは末尾が素の "limit" の
# 形もある（CLIが VXe("limit", …) を返す分岐）ので、そこだけ別に許す
HIT_RE = re.compile(
    rf"You{_AP}ve hit your (?:{_LABELS}|limit)\b"
    rf"|You{_AP}re out of usage credits"
    r"|Your org is out of usage\b"
    rf"|Your seat type doesn{_AP}t include usage\b"
    r"|Your usage allocation has been disabled\b"
    rf"|Your group{_AP}s usage limit is set to \$0"
    r"|Claude usage limit reached"
    r"|Credit balance (?:is )?too low"
)

# 接近（まだ動くが残りが少ない）
WARN_RE = re.compile(
    rf"Approaching (?:{_LABELS})\b"
    rf"|You{_AP}re close to your (?:{_LABELS})\b"
    rf"|You{_AP}ve used \d{{1,3}}% of your (?:{_LABELS})\b"
)

# 上限のあとに案内されるコマンド（=ユーザーが取れる選択肢）
CMD_LABELS = {
    "/usage-credits": "上限の調整・追加購入",
    "/model": "モデルを切り替える",
    "/upgrade": "プランを上げる",
    "/login": "APIキー課金のアカウントへ切り替える",
    "/effort": "effortを下げて続ける",
}
_CMD_RE = re.compile(
    r"/(usage-credits|model|upgrade|login|effort)\b"
    r"(?:\s+(opus|sonnet|haiku|fable|low|medium|high|xhigh|max))?")

# 案内文であることの裏づけ。コマンド名だけでは、入力欄に打ちかけの「/model」や
# 手順書の本文を拾ってしまう
_GUIDE_WORDS = (
    "to adjust", "to manage", "to raise", "to switch", "to continue", "to keep",
    "to finish", "to turn on", "to ask your admin", "to remove", "for more",
    "switch models", "more runway", "higher limit", "add funds", "runway",
    "keep working", "keep using",
)

_URL_RE = re.compile(r"(?:https?://|claude\.ai/)[^\s·、。]+")

SCAN_LINES = 60      # 画面末尾のこの行数だけ見る（上へ流れた過去の表示は拾わない）
ACTION_LINES = 8     # 上限行からこの行数先までを案内（選択肢）の探索範囲にする
ACTION_BACK = 3      # 同じく手前。上限は「詳しい1行＋短い再掲」の順で出ることがあり、
                     # URLや案内は先に出た行の側にある


def _clean(line: str) -> str:
    return " ".join(_BOX_RE.sub(" ", line).split())


def _actions(lines: list[str]) -> list[dict]:
    """案内行から、そのまま送れるコマンドの選択肢を組み立てる"""
    out, seen = [], set()
    for line in lines:
        low = line.lower()
        if not (any(w in low for w in _GUIDE_WORDS)
                or HIT_RE.search(line) or WARN_RE.search(line)):
            continue
        for m in _CMD_RE.finditer(line):
            cmd = "/" + m.group(1)
            text = f"{cmd} {m.group(2)}" if m.group(2) else cmd
            if text in seen:
                continue
            seen.add(text)
            out.append({"cmd": text, "label": CMD_LABELS[cmd], "line": line[:160]})
    return out


def detect(pane: str) -> dict | None:
    """ペインのテキストから上限の状態を読む。無ければNone。

    返り値: {"kind": "hit"|"warn", "message": 画面の文言,
             "actions": [{"cmd": "/usage-credits", "label": 和文, "line": 原文}],
             "url": 案内されたURL}
    """
    raw = pane.splitlines()[-SCAN_LINES:]
    lines = []
    for line in raw:
        t = _clean(line)
        # 入力欄のエコー・引用（「> …」）は画面に映っているだけの文字列で、
        # CLIが出した上限表示ではない
        lines.append("" if t.startswith(">") else t)
    hit = warn = -1
    for i, line in enumerate(lines):
        if not line:
            continue
        if HIT_RE.search(line):
            hit = i
        elif WARN_RE.search(line):
            warn = i
    idx = hit if hit >= 0 else warn
    if idx < 0:
        return None
    window = [l for l in lines[max(0, idx - ACTION_BACK):idx + ACTION_LINES + 1] if l]
    url = ""
    for line in window:
        m = _URL_RE.search(line)
        if m:
            url = m.group(0)
            break
    return {"kind": "hit" if hit >= 0 else "warn",
            "message": lines[idx][:200],
            "actions": _actions(window),
            "url": url}
