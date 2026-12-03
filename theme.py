"""テーマ（アクセントカラー）解決の単一ソース。server.py と setup.sh の両方から使う。

config.json の "theme" にプリセット名（purple / blue / teal / green / orange / graphite）
または任意の "#RRGGBB" を指定する。不正値・未指定は purple にフォールバック。
標準ライブラリのみ（setup.sh が /usr/bin/python3 で直接叩けること）。

CLI: python3 theme.py <テーマ名|#RRGGBB|config.jsonのパス> → パレットをJSON出力
"""
import json
import re
import sys

PRESETS = {
    "purple": "#7515FF",
    "blue": "#0A84FF",
    "teal": "#0FA3A3",
    "green": "#2FA05A",
    "orange": "#E8590C",
    "graphite": "#5E6470",
}
DEFAULT = "purple"
_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")


def resolve(theme) -> str:
    """テーマ指定をアクセントカラー（#RRGGBB）に解決する"""
    if not isinstance(theme, str):
        return PRESETS[DEFAULT]
    t = theme.strip()
    if t.lower() in PRESETS:
        return PRESETS[t.lower()]
    if _HEX.match(t):
        return t.upper()
    return PRESETS[DEFAULT]


def _rgb(c: str):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def _mix(c1: str, c2: str, t: float) -> str:
    """c1にc2をt(0..1)の割合で混ぜる"""
    a, b = _rgb(c1), _rgb(c2)
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def palette(theme) -> dict:
    """アクセントと派生色一式。派生の比率は既定の紫のときに手で合わせた値"""
    accent = resolve(theme)
    return {
        "accent": accent,
        "accent_bright": _mix(accent, "#ffffff", 0.25),    # アイコングラデ明側・ttyd blue相当
        "accent_brighter": _mix(accent, "#ffffff", 0.45),  # ttyd brightBlue相当
        "soft_light": _mix("#ffffff", accent, 0.10),       # ライトの淡色背景
        "soft_dark": _mix("#121017", accent, 0.25),        # ダークの淡色背景・ttyd選択色
        "is_default": accent == PRESETS[DEFAULT],
    }


def from_config(path: str) -> dict:
    try:
        cfg = json.loads(open(path).read())
    except Exception:
        cfg = {}
    return palette(cfg.get("theme", DEFAULT))


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else DEFAULT
    p = from_config(arg) if arg.endswith(".json") else palette(arg)
    print(json.dumps(p))
