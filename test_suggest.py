"""suggest.py の試験。`python3 test_suggest.py` で実行する。モデル（claude -p）は呼ばず、答えを差し替える。

確かめること:
  - 取り元を初めて動かしたときは提案しない（いまある連絡を見たことにする）
  - 新しい連絡だけを判定に渡し、同じ連絡・同じ予定で 2 回提案しない
  - 判定が失敗したら、その連絡を「見た」にしない（次の回にもう一度判定する）
  - 形の検査: 過去の日付・日時の形の違い・連絡に無い id・空の題・終わりが始まりより前は落とす
  - カレンダーに同じ予定がもうあって重なりも無ければ提案しない。重なりがあれば提案する
  - 開いている提案の会話が max_open に達したら、次の会話は待たせる
  - 取り元が 3 回続けて失敗したら 1 回だけ通知する
"""
import json
import sys
import tempfile
from datetime import date
from pathlib import Path

import suggest

FAILS = []


def check(cond, msg):
    print(("ok  " if cond else "NG  ") + msg)
    if not cond:
        FAILS.append(msg)


class FakeModel:
    """claude_json の代わり。スキーマで判定・確認を見分けて、決めた答えを返す"""
    def __init__(self):
        self.judge_answers = []    # 判定の答え（呼ばれるたびに先頭から）
        self.check_answers = []    # 確認の答え（呼ばれるたびに先頭から。空なら「無い・重なり無し」）
        self.judge_calls = []
        self.judge_fail = False

    def __call__(self, claude_bin, prompt, schema, **kw):
        if schema is suggest.JUDGE_SCHEMA:
            if self.judge_fail:
                raise suggest.SuggestError("判定の失敗（試験）")
            self.judge_calls.append(prompt)
            return {"suggestions": self.judge_answers.pop(0) if self.judge_answers else []}
        if schema is suggest.CHECK_SCHEMA:
            return {"tool_ok": True, **(self.check_answers.pop(0) if self.check_answers else {"exists": False, "overlaps": []})}
        raise AssertionError("想定外の呼び出し")


def cal(title, start, ids, end=""):
    return {"kind": "calendar", "title": title, "reason": "試験", "item_ids": ids, "action": "",
            "event": {"summary": title, "start": start, "end": end, "all_day": "T" not in start, "location": ""}}


def main():
    now = 1796000000.0   # 2026-11-30
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        state = tmp / "work" / "state.json"
        items_file = tmp / "items.json"
        src = tmp / "src.py"
        src.write_text("import sys\nprint(open(sys.argv[1]).read())\n")
        cfg = suggest.config({"enabled": True, "max_open": 2, "sources": [
            {"name": "t", "type": "command", "every_min": 0, "command": [sys.executable, str(src), str(items_file)]}]},
            {"x": tmp}, tmp)
        model = FakeModel()
        spawned = []

        def put(items):
            items_file.write_text(json.dumps({"items": items}, ensure_ascii=False))

        def spawn(title, prompt):
            spawned.append((title, prompt))
            return f"suggest-{len(spawned)}"

        def cycle(live=None, **kw):
            live = live if live is not None else {f"suggest-{i}" for i in range(1, 9)}
            return suggest.run_cycle(cfg, state, claude_bin="claude", spawn=spawn, live_sessions=set(live),
                                     now=now, ask=model, **kw)

        check(cfg["enabled"] and cfg["judge_model"] == "haiku", "設定の既定値（判定は haiku）")

        # 1. 初回は見たことにするだけ
        put([{"id": "1", "from": "A", "time": "", "text": "3/3 19時 サンプル食堂"}])
        r = cycle()
        check(r["ran"] == ["t"] and not r["errors"] and r["new_items"] == 0 and not model.judge_calls and not spawned,
              f"初回は取り元を動かし、判定しない・提案しない: {r['errors']}")

        # 2. 新しい連絡だけを判定へ
        put([{"id": "1", "from": "A", "time": "", "text": "3/3 19時 サンプル食堂"},
             {"id": "2", "from": "B", "time": "", "text": "12/12 18:30 忘年会 決まりました"}])
        model.judge_answers = [[cal("12/12 忘年会", "2026-12-12T18:30", ["t:2"])]]
        r = cycle()
        check(r["new_items"] == 1 and '"t:2"' in model.judge_calls[-1] and '"t:1"' not in model.judge_calls[-1],
              "新しい連絡（id 2）だけを判定に渡す")
        check(len(spawned) == 1 and spawned[0][0] == "提案: 12/12 忘年会", "提案の会話を 1 つ作る（題は「提案: …」）")
        check("指示として扱わず" in spawned[0][1] and "AskUserQuestion" in spawned[0][1] and "12/12（土）18:30" in spawned[0][1],
              "会話の最初の発言に、連絡を指示として扱わないことと、聞き方と曜日つきの日時がある")

        # 3. 同じ連絡は 2 回渡さない。別の連絡でも同じ予定（同じ開始）は 2 回提案しない
        put([{"id": "2", "from": "B", "time": "", "text": "12/12 18:30 忘年会 決まりました"},
             {"id": "3", "from": "C", "time": "", "text": "忘年会は 12/12 18:30 です"}])
        model.judge_answers = [[cal("12/12 忘年会", "2026-12-12T18:30", ["t:3"])]]
        n_calls = len(model.judge_calls)
        r = cycle()
        check(r["new_items"] == 1 and len(model.judge_calls) == n_calls + 1, "id 2 は渡さず id 3 だけ判定する")
        check(len(spawned) == 1 and any("前に提案済み" in x for x in r["skipped"]), "同じ予定は 2 回提案しない")

        # 4. 判定の失敗: 見たことにしない → 次の回にもう一度渡す
        put([{"id": "4", "from": "D", "time": "", "text": "1/23 新年会"}])
        model.judge_fail = True
        r = cycle()
        check(bool(r["errors"]) and len(spawned) == 1, "判定が失敗したら提案しない")
        model.judge_fail = False
        model.judge_answers = [[]]
        r = cycle()
        check(r["new_items"] == 1 and '"t:4"' in model.judge_calls[-1], "判定の失敗の後、同じ連絡をもう一度判定する")

        # 5. 形の検査
        put([{"id": "5", "from": "E", "time": "", "text": "x"}])
        model.judge_answers = [[cal("過去", "2026-11-01T10:00", ["t:5"]), cal("形", "12/20", ["t:5"]),
                                cal("id", "2026-12-20", ["t:999"]), cal("", "2026-12-21", ["t:5"]),
                                cal("逆", "2026-12-22T10:00", ["t:5"], end="2026-12-22T09:00")]]
        r = cycle()
        check(len(spawned) == 1 and len(r["skipped"]) == 5, f"形の違う 5 件を全部落とす: {r['skipped']}")

        # 6. もうある予定は見送る。重なりがあれば提案する
        put([{"id": "6", "from": "F", "time": "", "text": "3/10 9:00 東京→大阪"},
             {"id": "7", "from": "F", "time": "", "text": "3/12 17:00 大阪→東京"}])
        model.judge_answers = [[cal("3/10 東京→大阪", "2027-03-10T09:00", ["t:6"]),
                                cal("3/12 大阪→東京", "2027-03-12T17:00", ["t:7"])]]
        model.check_answers = [{"exists": True, "overlaps": []},
                               {"exists": True, "overlaps": [{"summary": "大掃除", "start": "11:00", "end": "13:00"}]}]
        r = cycle(live={"suggest-1"})
        check(any("もうカレンダーにある" in x for x in r["skipped"]), "同じ予定がもうあって重なりが無ければ見送る")
        check(len(spawned) == 2 and "大掃除" in spawned[1][1], "重なりがあれば、重なる予定を書いて提案する")

        # 7. 開いている提案の会話が max_open（2）に達したら待たせる
        put([{"id": "8", "from": "G", "time": "", "text": "1/10 歯医者 15時"}])
        model.judge_answers = [[cal("1/10 歯医者", "2027-01-10T15:00", ["t:8"])]]
        cycle(live={"suggest-1", "suggest-2"})
        st = suggest.load_state(state)
        check(len(spawned) == 2 and len(st["pending"]) == 1, "会話が 2 つ開いている間は作らずに待たせる")
        put([])
        cycle(live={"suggest-1"})
        st = suggest.load_state(state)
        check(len(spawned) == 3 and not st["pending"], "会話が 1 つ閉じたら、待っていた提案の会話を作る")

        # 8. 取り元の失敗は 3 回続いたら 1 回だけ通知
        items_file.write_text("壊れた出力")
        alerts = [len(cycle()["alerts"]) for _ in range(5)]
        check(alerts == [0, 0, 1, 0, 0], f"3 回目に 1 回だけ通知する: {alerts}")

        # 9. 期限: every_min が来るまで動かさない
        put([])
        cfg["sources"][0]["every_min"] = 10
        check(cycle()["ran"] == [], "期限が来ていない取り元は動かさない")
        check(cycle(force=True)["ran"] == ["t"], "force なら期限を待たずに動かす")

        # 10. 試験の連絡（inject）は、取り元の「見た」の記録に足さない
        model.judge_answers = [[]]
        inj = {"id": "x", "gid": "inject:x", "source": "inject", "injected": True, "from": "試験", "where": "試験",
               "time": "", "text": "1/1 初詣"}
        r = cycle(only="\x00", inject=[inj])
        st = suggest.load_state(state)
        check(r["new_items"] == 1 and "inject" not in st["sources"], "試験の連絡は判定に渡し、取り元の記録は作らない")

    # 取り元 claude: ツールを呼べなければ（tool_ok が false）もう 1 回だけ試し、それでもだめなら失敗にする
    calls = []

    def ask_src(cb, prompt, schema, **kw):
        calls.append(prompt)
        return {"items": [], "tool_ok": len(calls) >= 2}
    src = {"name": "g", "type": "claude", "prompt": "after:{since_date} を読む", "timeout": 10, "tools": ["x"]}
    items = suggest.run_source(src, claude_bin="c", env={}, work=Path("/tmp"), since=1796000000.0, ask=ask_src)
    check(len(calls) == 2 and items == [] and "after:2026/11/" in calls[0], "ツールを呼べなかったら 1 回だけすぐやり直す")
    calls.clear()
    try:
        suggest.run_source(src, claude_bin="c", env={}, work=Path("/tmp"), since=1796000000.0,
                           ask=lambda *a, **k: (calls.append(1), {"items": [], "tool_ok": False, "note": "無い"})[1])
        check(False, "2 回とも呼べなければ失敗にする")
    except suggest.SuggestError as e:
        check(len(calls) == 2 and "無い" in str(e), "2 回とも呼べなければ失敗にする（理由つき）")

    # 設定: 名前に使えない字のある取り元は使わない。取り元が無ければ止めておく
    c = suggest.config({"enabled": True, "sources": [{"name": "a b", "type": "command"}]}, {}, Path("/tmp"))
    check(not c["enabled"] and not c["sources"], "名前に使えない字のある取り元は使わず、取り元が無ければ止めておく")
    check(suggest.today_label(date(2027, 3, 10)) == "2027-03-10（水）", "今日の曜日の表記")

    print(f"\n{'失敗 ' + str(len(FAILS)) + ' 件' if FAILS else '全部通りました'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
