"""Read local usage evidence without API calls or credentials."""
import datetime as dt
import json
import math
import time
from pathlib import Path


def tail_objects(path, size=2_000_000):
    with Path(path).open('rb') as f:
        f.seek(0, 2)
        start = max(0, f.tell() - size)
        f.seek(start)
        if start:
            f.readline()
        lines = f.read().splitlines()
    for line in lines:
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                yield obj
        except (ValueError, UnicodeDecodeError):
            continue


def epoch(value):
    try:
        if isinstance(value, (int, float)):
            return float(value)
        return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def row(label, percent, reset):
    try:
        pct = float(percent)
        if not math.isfinite(pct):
            return None
    except (ValueError, TypeError):
        return None
    end = epoch(reset)
    return {'label': label, 'percent': round(max(0, min(100, pct))),
            'resets_at': dt.datetime.fromtimestamp(end, dt.timezone.utc).isoformat() if end else '',
            'expired': bool(end and end <= time.time())}


def read_usage(home=None):
    home = Path(home or Path.home())
    result = []
    for provider in ('Claude', 'Codex'):
        rows, updated = [], None
        try:
            if provider == 'Claude':
                p = home / '.claude/.usage-cache.json'
                d = json.loads(p.read_text())
                updated = p.stat().st_mtime
                for lim in d.get('limits') or []:
                    label = {'session': '5h', 'weekly_all': '週'}.get(lim.get('kind'))
                    if lim.get('kind') == 'weekly_scoped':
                        label = (((lim.get('scope') or {}).get('model') or {}).get('display_name') or 'モデル') + '週'
                    if label:
                        rows.append(row(label, lim.get('percent'), lim.get('resets_at')))
                if not rows:
                    for key, label in [('five_hour', '5h'), ('seven_day', '週')]:
                        lim = d.get(key) or {}
                        rows.append(row(label, lim.get('utilization'), lim.get('resets_at')))
            else:
                files = sorted((home / '.codex/sessions').glob('*/*/*/rollout-*.jsonl'),
                               key=lambda p: p.stat().st_mtime, reverse=True)[:8]
                newest = None
                for p in files:
                    for event in tail_objects(p):
                        payload = event.get('payload') or {}
                        lim = payload.get('rate_limits')
                        if not isinstance(lim, dict) or lim.get('limit_id') not in (None, 'codex'):
                            continue
                        stamp = epoch(event.get('timestamp'))
                        if stamp is not None and (newest is None or stamp > newest[0]):
                            newest = (stamp, lim)
                if newest:
                    updated, d = newest
                    for key in ('primary', 'secondary'):
                        lim = d.get(key)
                        if not isinstance(lim, dict):
                            continue
                        minutes = lim.get('window_minutes')
                        label = '週' if minutes == 10080 else '5h' if minutes == 300 else f'{minutes}分' if minutes else key
                        rows.append(row(label, lim.get('used_percent'), lim.get('resets_at')))
        except (OSError, ValueError, TypeError):
            pass
        result.append({'provider': provider, 'limits': [r for r in rows if r],
                       'updated': dt.datetime.fromtimestamp(updated, dt.timezone.utc).isoformat() if updated else None,
                       'stale': updated is None or time.time() - updated > 300})
    return {'providers': result}


def terminal(data):
    parts = []
    for p in data['providers']:
        limits = ['%s%s' % (r['label'], '更新待ち' if r['expired'] else f"残{100-r['percent']}%") for r in p['limits']]
        stamp = ''
        if p['stale'] and p['updated']:
            stamp = '@' + dt.datetime.fromisoformat(p['updated']).astimezone().strftime('%m/%d %H:%M')
        parts.append(p['provider'] + ' ' + (' '.join(limits) or '未取得') + stamp)
    return ' | '.join(parts)


if __name__ == '__main__':
    import sys
    # Refresh only the terminal display's existing Claude cache; never invoke a model.
    import subprocess
    home = Path.home()
    fetcher = home / '.claude/statusline-usage-fetch.sh'
    cache = home / '.claude/.usage-cache.json'
    attempt = home / '.tmux/.usage-refresh-at'
    def age(path):
        try:
            return time.time() - path.stat().st_mtime
        except OSError:
            return float('inf')
    if fetcher.is_file() and age(cache) > 60 and age(attempt) > 60:
        try:
            attempt.parent.mkdir(exist_ok=True)
            attempt.touch()
            subprocess.Popen(['/bin/bash', str(fetcher)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError:
            pass
    data = read_usage()
    print(json.dumps(data, ensure_ascii=False) if '--json' in sys.argv else terminal(data))
