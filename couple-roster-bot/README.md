# couple-roster-bot

夫婦二人の LINE から、親戚・知人の名前・住所・間柄を登録・検索する名簿サービス
（[PROPOSAL-0021](../docs/PROPOSALS/0021-couple-roster-bot.md)）。

- Mac mini の Docker Compose で動かす（SQLite）。LINE の Webhook は専用の Tailscale Funnel で受ける
- 同じイメージが `DATABASE_URL` を Postgres にするだけで Cloud Run でも動く（テストは SQLite と Postgres の両方で流す）

## いまできること（PR1）

| トーク | 動き |
|---|---|
| `検索 山田` | 名前・ふりがな・郵便番号・住所・メモの部分一致。語を空白で区切ると「すべてを含む人」 |
| `一覧` / `一覧 親戚` / `一覧 妻側` | ふりがな順に 10 人ずつ。「次へ」で続き |
| `使い方` | コマンドの一覧 |

登録・編集のフォーム（LIFF）・重複の判定は PR2、スプレッドシートへの書き出しとバックアップは PR3、
スプレッドシートからの取り込みは PR4 で足す。それまでの動作確認用のデータは CLI で入れる。

```sh
make add ARGS='--name "山田 太郎" --kana やまだたろう --postal 1000001 --address 東京都千代田区千代田1-1 --relation 親戚 --side 夫側'
make search Q=山田
```

## 初期設定（Mac mini）

1. **LINE**: LINE Developers で、このサービス専用のプロバイダ（または既存のプロバイダ）に Messaging API チャンネルを作る。
   - 応答メッセージ・あいさつメッセージは「オフ」、Webhook は「オン」
   - チャネルシークレットと、長期のチャネルアクセストークンを控える
2. **Tailscale**: 管理画面で HTTPS 証明書と Funnel を有効にし、auth key を発行する（`config/tailscale.env.example` に手順）
3. 設定ファイルを作る

   ```sh
   cp config/local.env.example config/local.env          # LINE の値と、二人の userId を入れる
   cp config/tailscale.env.example config/tailscale.env  # TS_AUTHKEY を入れる
   ```

4. 起動する: `make up`（backend + Funnel）。手元だけで確かめるときは `make up-private`（`http://127.0.0.1:8003/health`）
5. LINE Developers の Webhook URL に `https://couple-roster.<tailnet>.ts.net/api/line/webhook` を入れて「検証」
6. 二人とも Bot を友だち追加し、`使い方` と送って返事が来ることを確かめる

## 開発

```sh
make install
make test      # SQLite だけ
make test-pg   # SQLite と Postgres (docker で postgres:16 を一時的に立てる)
make lint
```

Postgres のテストは `ROSTER_TEST_POSTGRES_URL` があるときだけ動く。そのデータベースは毎回 `public` スキーマを
作り直すので、テスト専用のものを指定すること。

## 運用の約束

- `data/roster.db` に書くのは backend の 1 プロセスだけ。ホストの macOS から直接開かない（調べるときは `make sh-db`）
- ログに名前・住所・トークの本文を出さない。許可していない人からのイベントは userId のハッシュだけ残して捨てる
- Funnel で公開するのは `/api/line/` だけ（PR2 で `/liff/`・`/api/liff/` を足す）
