# Remote Code（Mac のサーバ）

iPhone のアプリ「Remote Code」から、Mac で動いている Claude Code の会話・ターミナル・ファイルを操作するための、Mac 側のサーバです。

- Mac と iPhone は Tailscale でつなぎます。サーバは Mac の中（127.0.0.1）だけで待ち受け、Tailscale の中だけに公開します
- アプリからの要求は、接続した端末ごとのアクセストークンですべて照合します

## 必要なもの

- macOS 15 以降の Mac（サーバを置く Mac。スリープしない設定がおすすめです。導入のスクリプトは、14 以前なら止まって案内します）
- [Homebrew](https://brew.sh)
- [Claude Code](https://code.claude.com/docs)（ターミナルで一度 `claude` を開いてログインしておく）
- [Tailscale](https://tailscale.com/download)（Mac と iPhone の両方にインストールし、同じアカウントでログイン）
- Tailscale の管理画面の [DNS の設定](https://login.tailscale.com/admin/dns)で、MagicDNS と HTTPS Certificates を有効にしておく（iPhone から `https://<Mac の名前>.<tailnet>.ts.net` で接続するのに必要です。導入のスクリプトは、無効なら止まって案内します）
- iPhone の「Remote Code」アプリ

## インストール

ターミナルで次の 1 行を実行します。`~/RemoteCode` に置き、常駐の登録・Claude Code の設定・Tailscale の公開までを行い、最後に QR を出します。

```bash
curl -fsSL https://raw.githubusercontent.com/kmczk/remote-code/main/install.sh | bash
```

iPhone のアプリで「QR を読む」を押し、ターミナル（または開いた画像）の QR を読むと接続できます。QR のペアリングコードは 24 時間・1 回だけ使えます。別の端末を接続するときは、アプリの設定の「別の端末をつなぐ」で新しい QR を出します。

インストールすると、次を追加します。

- `~/Library/LaunchAgents` に `com.remotecode.server`（サーバ）と `com.remotecode.term-relay`（ターミナル）
- `~/.claude/settings.json` に `autoUpdatesChannel: "stable"`・`minimumVersion` と、選択肢をアプリに出すためのフック（`hooks/ask-capture.py`）。前の設定は控えを置きます
- Tailscale serve の `/`（サーバ）と `/term`（ターミナル）

## 更新

アプリの「サーバを更新」から更新できます。`config.json`・`extensions/`・会話の添付（`uploads/`）など、使う人が追加した物は更新で変更しません。

## アンインストール

```bash
~/RemoteCode/uninstall.sh                  # 常駐・Tailscale の公開・Claude Code の設定に追加した物を削除する
~/RemoteCode/uninstall.sh --remove-folder  # さらにフォルダも削除する
```
