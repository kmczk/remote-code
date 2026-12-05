# カードと資料のページ

自分のスクリプトや Claude Code のスキルから、Remote Code の iPhone の画面に物を出すための口です。

- **カード**: 会話（tmux のセッション）ごとに、チェックリスト・箇条書き・リンク・工程の進み具合を出す。iPhone で付けたチェックは Mac から読める。カードにはボタンを 3 つまで置ける
- **資料のページ**: 選んだフォルダの HTML のページを iPhone で開く。ページの中のチェックや入力は Mac に残せる

見本は `examples/todo-card/`（やることリストをカードにする Claude Code のスキル）です。

口はどれも `http://127.0.0.1:<port>`（`config.json` の `port`。既定は 8787）にあります。カードを置けるのは Mac の中からだけです。

## カード

### 置く・読む・消す

コマンドの `bin/rc-card` を使うのが簡単です。

```bash
~/RemoteCode/bin/rc-card put today card.json   # 置く（同じ名前は置き換える）。- で標準入力から
~/RemoteCode/bin/rc-card get                   # この会話のカードを JSON で出す
~/RemoteCode/bin/rc-card rm today              # 消す
```

tmux の中で動かすと、その会話に置きます。外からは `--session <セッションの名前>` を付けます。

口を直に呼ぶときは次のとおりです。

| 口 | 本文・引数 | 返り |
|---|---|---|
| `POST /api/cards` | `{"session": "<セッション>", "id": "<カードの名前>", "card": {…}}`（`"card": null` で消す） | `{"ok": true, "rev": 3}` |
| `GET /api/cards?session=<セッション>` | | `{"rev": 3, "cards": [{"id": …, "kind": …, …, "updated": <epoch 秒>}]}` |

- カードの名前は英数・`-`・`_` の 40 字まで。1 つの会話に 20 枚まで、1 枚 16KB まで
- `rev` は、置く・消す・チェックのたびに 1 増える番号です
- 形が合わないときは 400 で、`detail` に合わない所が書いてあります
- 会話を閉じてもカードは残ります。消すか、`ttl` を付けてください

### カードの形

どのカードにも置ける欄:

| 欄 | 中身 |
|---|---|
| `kind` | `checklist`・`list`・`links`・`progress` のどれか |
| `title` | 見出し（80 字まで） |
| `buttons` | ボタン（3 つまで。下の「ボタン」） |
| `ttl` | 秒。置いてからこの秒数がたつと出なくなる |

種類ごとの中身（文字はどれも 200 字まで）:

```json
{"kind": "checklist", "title": "今日やること",
 "items": [{"id": "t1", "text": "見積を送る", "checked": false}]}

{"kind": "list", "title": "決めたこと", "items": [{"text": "公開は金曜"}]}

{"kind": "links", "title": "作ったページ", "items": [{"text": "比較表", "url": "https://example.com/compare"}]}

{"kind": "progress", "title": "動画を書き出す", "finish": 1796290000,
 "steps": [{"name": "書き出し", "state": "running", "done": 12, "total": 40}, {"name": "アップロード", "state": "pending"}]}
```

- `checklist`: 項目は 50 個まで。`id` は英数・`-`・`_` で、カードの中で重ねない
- `list`: 項目は 50 個まで
- `links`: 項目は 20 個まで。`url` は https か http
- `progress`: 工程は 20 個まで。`state` は `done`・`running`・`pending`。`done`・`total` は数で進む工程の進み具合。`finish` は終わる見込みの時刻（epoch 秒）

### チェックを読む

iPhone でチェックを付けると、カードの `items` の `checked` が替わり、`rev` が増えます。`rc-card get`（`GET /api/cards`）で読んでください。ファイルはサーバのフォルダの `cards/<セッション>.json` です。

### ボタン

```json
{"label": "LINE で送る", "action": "open", "url": "https://line.me/R/msg/text/?…"}
{"label": "残りを頼む", "action": "ask", "text": "チェックの付いていない項目を進めて"}
{"label": "Mac で送る", "action": "run", "command": "line-send"}
{"label": "sample-app を開く", "action": "session", "session": "sample-app"}
```

| action | 押したときの動き |
|---|---|
| `open` | iPhone で `url` を開く（https・http・mailto・sms・tel・line） |
| `ask` | その会話の Claude Code に `text` を送る（2000 字まで） |
| `run` | Mac で、登録したコマンド `command` を動かし、出力を iPhone に出す |
| `session` | 同じ Mac の別のセッション（tmux のセッションの名前 `session`。英数・-・_ の 32 字まで）を、通知を押したときと同じように開く。その名前のセッションが無ければ、開かずに知らせを出す |

`label` は 20 字まで。

#### Mac のコマンドを登録する（`run`）

`run` のボタンで動くのは、サーバのフォルダの `card-commands.json` に登録したコマンドだけです。iPhone からは登録できません。登録していない名前のボタンは、押しても動きません。

```json
{
  "line-send": {"argv": ["/Users/<名前>/bin/line-send", "--draft"], "timeout": 60}
}
```

- 名前は英数・`-`・`_` の 40 字まで。`argv` はコマンドと引数の並び（シェルを通さない）
- 動くとき: 作業フォルダはサーバのフォルダで、標準入力はありません。環境変数 `RC_SESSION`（会話）・`RC_CARD`（カードの名前）・`RC_BUTTON`（ボタンの番号）が付きます
- `timeout` の秒数（既定 60、上限 600）を過ぎると止めます。出力は最後の 2000 字を iPhone に出します
- 同じボタンのコマンドが動いている間は、もう一度押しても動きません

## 資料のページ

### フォルダを選ぶ

iPhone のアプリの資料の画面で、家のフォルダの下のフォルダを 1 つ選びます。中の .html・.htm・.pdf と、index.html を持つフォルダが一覧に並び、アプリの中で開けます。

ページは Remote Code のサーバと同じ所から開くので、ページの中のスクリプトは Remote Code のサーバを操作できます。資料のフォルダには、自分（か自分の Claude Code）で作ったページだけを置いてください。

### ページの値を残す

ページの中のチェックや入力を Mac に残せます。iPhone のアプリを入れ直しても、ほかの iPhone から開いても同じ値になります（ページの中の `localStorage` は端末ごとです）。

```html
<script src="/rc-page.js"></script>
<script>
  rcPage.get().then(function (v) { /* v は前に残した値（無ければ null） */ });
  rcPage.set({done: ["t1", "t3"]});   // JSON にできる値なら何でも（64KB まで）
</script>
```

Mac から読むときは `GET /api/page-values?page=<フォルダの中のパス>`（例 `todo/index.html`）です。返りは `{"page": …, "value": …, "rev": …, "updated": …}` です。値はサーバのフォルダの `page-values/` に残り、ページを消しても消えません。
