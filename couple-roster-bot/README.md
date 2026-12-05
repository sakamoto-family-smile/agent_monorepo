# couple-roster-bot

夫婦二人の LINE から、親戚・知人の名前・住所・間柄を登録・検索する名簿サービス
（[PROPOSAL-0021](../docs/PROPOSALS/0021-couple-roster-bot.md)）。

- Mac mini の Docker Compose で動かす（SQLite）。LINE の Webhook は専用の Tailscale Funnel で受ける
- 同じイメージが `DATABASE_URL` を Postgres にするだけで Cloud Run でも動く（テストは SQLite と Postgres の両方で流す）

## できること

| LINE | 動き |
|---|---|
| リッチメニュー「登録」 / `登録` | フォーム（LIFF）を開く。郵便番号から住所を補完。保存の前に重複を判定する |
| `検索 山田` | 名前・ふりがな・郵便番号・住所・メモの部分一致。語を空白で区切ると「すべてを含む人」 |
| `一覧` / `一覧 親戚` / `一覧 妻側` | ふりがな順に 10 人ずつ。「次へ」で続き |
| カードの「編集する」 | フォームで直す・削除する（削除は 30 日以内なら戻せる） |
| `重複` | 今の名簿の「同じ人」「同じ人かも」の組を 10 組まで |
| `書き出し` / `書き出し 上書き` | 全員をスプレッドシートの「名簿」シートに書き出してリンクを返す（下の「スプレッドシート」） |
| `使い方` | コマンドの一覧 |

**重複の判定**（`app/dedupe.py`。空白・全角半角・カタカナ・「一丁目2番3号」と「1-2-3」をそろえてから比べる）

| 判定 | 条件 | フォームで保存するとき |
|---|---|---|
| 同じ人 | 名前が同じで、郵便番号か住所も同じ | 止めて候補を見せる。「別の人として保存する」で保存できる |
| 同じ人かも | 名前が同じで住所が違う / ふりがなが同じで郵便番号か住所も同じ | 候補を見せるだけ |
| 同じ住所 | 住所だけ同じ（家族） | 候補を見せるだけ |

削除済みの人と重なるときは「この人を戻す」を出す。二人が同じ人を同時に直したときは、後から保存した方に
「開き直してください」と出す（`version` で検出）。

### スプレッドシート

- 「名簿」シートを丸ごと書き換える（間柄 → ふりがな順）。右端の灰色の `id` / `version` 列は、取り込み（PR4）で使う
- 書き出す前に共有先を確かめ、`SHEETS_ALLOWED_SHARE_EMAILS` とサービスアカウント以外への共有・リンク共有があれば止める
- シートに取り込んでいない変更（`id` の無い行・直した行）があれば止める。捨ててよいときは `書き出し 上書き`
- 値は RAW で書く（`=` で始まる値も数式にしない）

スプレッドシートからの取り込みは PR4 で足す。

### バックアップ（Mac mini）

- `BACKUP_SCHEDULE_ENABLED=true` のとき、毎日 3 時以降に `data/backup/roster-YYYYMMDD.db` を作る（14 世代）。
  あわせて、削除から 30 日過ぎた人を消す。`HEALTHCHECK_PING_URL` があれば 5 分おきに ping（失敗は `/fail`）
- 外部 SSD への写し: `ROSTER_OFFSITE_DIR=/Volumes/<SSD>/couple-roster make offsite-install`（毎日 4:40。launchd）
- 戻すとき: `make down` → `data/roster.db*` を退避 → `data/backup/roster-YYYYMMDD.db` を `data/roster.db` に写す → `make up`

```sh
make add ARGS='--name "山田 太郎" --kana やまだたろう --postal 1000001 --address 東京都千代田区千代田1-1 --relation 親戚 --side 夫側'
make search Q=山田
```

## 初期設定（Mac mini）

1. **LINE**: LINE Developers で、このサービス専用のプロバイダ（または既存のプロバイダ）に Messaging API チャンネルを作る。
   - 応答メッセージ・あいさつメッセージは「オフ」、Webhook は「オン」
   - チャネルシークレットと、長期のチャネルアクセストークンを控える
2. **LIFF**: 同じプロバイダに LINE ログインチャンネルを作り、LIFF アプリを足す（サイズ Full、エンドポイント URL は
   `https://couple-roster.<tailnet>.ts.net/liff/form.html`、Scope は `openid` と `profile`）。LIFF ID とチャネル ID を控える。
   LINE ログインチャンネルは「公開済み」にする（開発中のままだと管理者以外がフォームを開けない）
3. **Tailscale**: 管理画面で HTTPS 証明書と Funnel を有効にし、auth key を発行する（`config/tailscale.env.example` に手順）
4. 設定ファイルを作る

   ```sh
   cp config/local.env.example config/local.env          # LINE・LIFF の値と、二人の userId を入れる
   cp config/tailscale.env.example config/tailscale.env  # TS_AUTHKEY を入れる
   ```

5. 起動する: `make up`（backend + Funnel）。手元だけで確かめるときは `make up-private`（`http://127.0.0.1:8003/health`）
6. LINE Developers の Webhook URL に `https://couple-roster.<tailnet>.ts.net/api/line/webhook` を入れて「検証」
7. リッチメニューを登録する: `make richmenu`
8. **スプレッドシート**: `config/local.env.example` の手順でサービスアカウントの鍵を `config/google/sa.json` に置き、
   スプレッドシートを二人とサービスアカウントにだけ共有する。LINE で `書き出し` と送って確かめる
9. **バックアップ**: `make backup-now` で 1 回作り、`make offsite-install` で外部 SSD への写しを登録する
10. 二人とも Bot を友だち追加し、`使い方` と送って返事が来ること、「登録」でフォームが開くことを確かめる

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
- Funnel で公開するのは `/api/line/`・`/liff/`・`/api/liff/` だけ。フォームの API は LIFF の ID トークンを LINE で検証し、
  許可した二人だけを通す。誰が変えたかはトークンの userId で記録する
