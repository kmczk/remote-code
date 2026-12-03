---
name: todo-card
description: やることリストを Remote Code のカード（チェックリスト）にして、iPhone の会話の画面に出す。「やることリストをカードにして」「今日のタスクをカードで」「チェックリストを iPhone に出して」で使う。iPhone で付けたチェックは、あとで読んで次の作業に使う。
---

# やることリスト → Remote Code のカード

Remote Code（iPhone から Mac の Claude Code を操作するアプリ）の会話の画面に、チェックリストのカードを出す見本のスキル。
カードの口の説明は Remote Code のフォルダの `CARDS.md`。

使い方: このフォルダを `~/.claude/skills/todo-card/` に写す。Remote Code は `~/RemoteCode` に入っている前提（違う所なら、下の `~/RemoteCode` を読み替える）。

## 手順

1. 頼まれた内容から、やることを 3〜15 個の短い項目（1 項目 200 字まで）にする。順番は手を付ける順
2. 次の形の JSON を作る。`id` は項目ごとに英数で付け（`t1`, `t2` …）、`checked` は最初は全部 `false`

   ```json
   {
     "kind": "checklist",
     "title": "今日やること",
     "items": [
       {"id": "t1", "text": "見積を送る", "checked": false},
       {"id": "t2", "text": "請求書を作る", "checked": false}
     ],
     "buttons": [
       {"label": "残りを頼む", "action": "ask", "text": "todo-card のカードで、チェックの付いていない項目を上から進めて"}
     ]
   }
   ```

3. この会話（tmux のセッション）にカードを置く。同じ名前（`todo`）で置き直すと置き換わる

   ```bash
   ~/RemoteCode/bin/rc-card put todo - <<'JSON'
   （2 の JSON）
   JSON
   ```

4. 「iPhone の会話の画面にカードを出しました」と 1 行で伝える

## チェックを読む

使う人が「残りを頼む」のボタンを押したとき（その文が会話に届く）や、「カードの続きをやって」と頼んだときは、先にチェックの状態を読む。

```bash
~/RemoteCode/bin/rc-card get
```

`cards` のうち `id` が `todo` のカードの `items` で、`checked` が `false` の項目が残り。1 つ終えるたびに、その項目の `checked` を `true` にして 3 と同じように置き直す（iPhone の画面も替わる）。全部終わったら `~/RemoteCode/bin/rc-card rm todo` で消してよいかを聞く。

## してはいけないこと

- カードに、パスワード・トークン・個人の連絡先を書かない（カードは Mac のファイルに残る）
- `run` のボタン（Mac のコマンドを動かす）は、使う人が `card-commands.json` に登録したコマンドの名前だけを使う。登録を勝手に足さない
