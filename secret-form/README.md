# secret-form

LINE のトークンのような秘密の値を、iPhone から Mac の設定ファイルに直接入れるためのページ。
チャットにもシェルの履歴にも値を残さずに済む。必要なときだけ動かし、入力が終わるか時間が来ると閉じる。

```bash
cd secret-form
python3 -m secret_form household                                      # 家計ボットの 4 項目と表示名
python3 -m secret_form household --only LINE_CHANNEL_ACCESS_TOKEN     # トークンの更新だけ
```

| 名前 | 書き込む先 | 入れるもの |
|---|---|---|
| `household` | `lifeplanner-agent/config/local.env` | LINE、使う人、Claude の定額プランのトークン |
| `stock` | `stock-analysis-agent/config/local.env` | LINE、使う人、Brave、EDINET |
| `fujisawa` | `fujisawa-info-bot/config/local.env` | LINE |
| `golf-notes` | `golf-notes-agent/config/local.env` | LINE、使う人 |
| `couple-roster` | `couple-roster-bot/config/local.env` | LINE、使う人 |
| `security-notify` | `security-platform/config/notify.env` | LINE、通知先、GitHub (Issues) |
| `security-remediation` | `security-platform/config/remediation.env` | GitHub (自動改修の PR) |

設定ファイルがまだ無ければ、隣の `.example` から作る。保存した値は、エージェントを起動し直すと反映される。
LLM gateway のキーや DB のパスワードは各エージェントの `make` が書くので、ここでは扱わない。
Claude の定額プランのトークンは Mac で `claude setup-token` を動かして発行するので、これも扱わない。

出てきた `https://<Mac の名前>.<tailnet>.ts.net:8443/<乱数>` を、Tailscale をオンにした iPhone で開く。
標準ライブラリだけで動く (macOS 標準の Python 3.9 以上)。既定では 15 分で閉じる (`--minutes`、最大 60)。

## 守り方

- `127.0.0.1` で待ち受け、`tailscale serve` で tailnet の中にだけ HTTPS で出す。Funnel (インターネット公開) は使わない。
- 開けるのは、この Mac の持ち主のアカウントでつないだ端末だけ (`Tailscale-User-Login`)。タグ付きの端末は開けない。
- 同じ Mac のコンテナからは `127.0.0.1` に届き、このヘッダも偽れるので、URL の乱数でも守る。
- 保存済みの値も貼られた値も、画面・標準出力・ログに出さない。標準出力に出るのは項目名だけ。
- 書き込めるファイルと項目は `secret_form/forms.py` に登録したものだけ。形を確かめ、env ファイルを壊す文字は通さない。
- アクセストークンは、保存する前に LINE に接続して確かめる。

## 項目を足す

`secret_form/forms.py` の `FORMS` に、書き込むファイルと項目 (名前・場所の説明・形・コピー元のリンク) を足す。
LINE の項目は `_line_secret` などの共通の定義を使う。
`pattern` は、改行・`$`・引用符・`#`・空白を通さない形にする。

## テスト

```bash
python3 -m unittest
```
