# ライフプランナーエージェント (lifeplanner-agent)

Money Forward ME の家計データを起点に、家族単位のライフプランニング・長期シミュレーション・ライフイベント（出産・住宅購入・車買替等）ごとの費用増加検討を、対話型 AI エージェントで支援するシステム。

> **Status**: Phase 4 進行中 (LINE 操作の拡充 + Phase 5 計画は [`docs/DESIGN.md §6`](docs/DESIGN.md))
>
> 設計書 / 機能要件 / 非機能要件 / アーキテクチャは [`docs/DESIGN.md`](docs/DESIGN.md) を参照。

---

## 0. Quickstart

### 0.1 前提ツール

| ツール | バージョン | 備考 |
|---|---|---|
| Python | 3.12+ | `pyproject.toml` で指定 |
| uv | 最新 | パッケージ管理 (`curl -LsSf https://astral.sh/uv/install.sh \| sh`) |
| Docker / Docker Compose | 任意 | `docker compose up` で一括起動する場合のみ |
| gcloud CLI | 任意 | `LLM_PROVIDER=vertex` で ADC を使う場合 |

### 0.2 初期セットアップ

```bash
cd agent_monorepo/lifeplanner-agent

# 1. 環境変数テンプレートをコピー
cp .env.example .env
# → .env を編集して必要なキーを設定 (最低限は何も設定しなくても LLM_MOCK_MODE=true で起動可)

# 2. 依存インストール (dev 含む)
make install

# 3. ローカル SQLite を使う場合、起動時に自動で DB 初期化されるためマイグレーション不要
#    Postgres を使う場合のみ:
#    DB_URL=postgresql+asyncpg://... uv run alembic upgrade head

# 4. MF ME CSV を配置 (任意、Phase 1+ の /api/upload で使用)
mkdir -p data/mf_csv
cp ~/Downloads/収入・支出詳細_*.csv data/mf_csv/
```

### 0.3 起動

```bash
# ローカル (FastAPI のみ、SQLite)
make run                 # → http://127.0.0.1:8001

# または Docker Compose (ホットリロード付き)
HOST_UID=$(id -u) HOST_GID=$(id -g) docker compose up --build    # → http://127.0.0.1:8001

# ヘルスチェック
curl http://127.0.0.1:8001/health
# → {"status":"ok","service":"lifeplanner-agent","db":"ok","last_import_at":null,"last_backup_at":null}
#   DB に届かないときは 503

# OpenAPI ドキュメント (Swagger UI)。APP_ENV=local のときだけ
open http://127.0.0.1:8001/docs
```

### 0.4 テスト・静的解析

```bash
make test         # pytest
make lint         # ruff check
make format       # ruff format + --fix
make check        # lint + test
```

### 0.5 主要 API エンドポイント

すべて `X-Household-ID` ヘッダで世帯を指定（未指定時は `DEV_HOUSEHOLD_ID` フォールバック）。

| メソッド | パス | 用途 |
|---|---|---|
| `POST` | `/api/upload` | MF ME CSV をアップロードして取り込み |
| `GET` | `/api/transactions` | 取引一覧（期間・カテゴリでフィルタ） |
| `GET` | `/api/summary` | 月次サマリ（収入・支出・カテゴリ別） |
| `GET` | `/api/networth` | 純資産スナップショット |
| `GET` | `/api/anomalies` | 異常値検知（外れ値の取引） |
| `GET/POST/DELETE` | `/api/profile/members` | 世帯メンバー管理 |
| `GET/POST/DELETE` | `/api/profile/assets` | 資産管理 |
| `GET/POST/DELETE` | `/api/profile/liabilities` | 負債管理 |
| `GET/POST` | `/api/scenarios` | シナリオ一覧 / 作成 |
| `POST` | `/api/scenarios/{id}/events` | シナリオにライフイベント追加 |
| `POST` | `/api/scenarios/{id}/simulate` | 30年プロジェクション実行 |
| `POST` | `/api/scenarios/compare` | 複数シナリオの決定論的差分 |
| `POST` | `/api/chat` | LLM アドバイザー（シナリオ要約・比較解説） |
| `POST` | `/api/line/webhook` | **LINE Bot Webhook** (署名検証と許可リストの確認だけして 200 を返し、処理は後で行う) |
| `GET` | `/liff/link.html` | **LIFF ページ** (LINE Login → ID トークンを POST) |
| `POST` | `/api/line/liff-login` | LIFF から受けた ID トークンを検証して世帯連携 (許可リストの人だけ) |

#### 使い方例

```bash
# MF CSV アップロード
curl -X POST http://127.0.0.1:8001/api/upload \
  -H "X-Household-ID: dev-household-00000000" \
  -F "file=@data/mf_csv/収入・支出詳細_2026-04-01_2026-04-30.csv"

# 期間サマリ (start / end は YYYY-MM-DD、省略時は当月)
curl "http://127.0.0.1:8001/api/summary?start=2026-04-01&end=2026-04-30" \
  -H "X-Household-ID: dev-household-00000000"

# シナリオ作成 (primary_salary / start_year は必須)
curl -X POST http://127.0.0.1:8001/api/scenarios \
  -H "X-Household-ID: dev-household-00000000" \
  -H "Content-Type: application/json" \
  -d '{
        "name": "base",
        "description": "現状維持",
        "primary_salary": 6000000,
        "start_year": 2026,
        "horizon_years": 30
      }'

# 30年プロジェクション実行
curl -X POST http://127.0.0.1:8001/api/scenarios/1/simulate \
  -H "X-Household-ID: dev-household-00000000"

# LLM 要約（LLM_MOCK_MODE=true 時は決定論モック応答）
curl -X POST http://127.0.0.1:8001/api/chat \
  -H "X-Household-ID: dev-household-00000000" \
  -H "Content-Type: application/json" \
  -d '{"scenario_ids":[1,2],"question":"どちらが有利？"}'
```

### 0.6 環境変数サマリ

主要なもののみ。詳細は `.env.example` 参照。

| 変数 | 既定 | 用途 |
|---|---|---|
| `APP_ENV` | `local` | `local` では起動時にテーブルを自動作成。それ以外では SQLite に Alembic の migration を適用し、`/docs` を出さない |
| `LOG_LEVEL` | `info` | ログレベル |
| `ALLOWED_HOSTS` | (空) | Webhook 以外の API を開く Host の追加分 (カンマ区切り)。`localhost` と `127.0.0.1` は常に可、ほかは 403 |
| `HOUSEHOLD_API_ENABLED` | `true` | `false` で Webhook と `/health` 以外を 403 にする (常駐の compose では既定 `false`) |
| `DB_URL` | `sqlite+aiosqlite:///data/lifeplanner.db` | DB 接続文字列 |
| `MF_CSV_DIR` | `data/mf_csv` | CSV 配置先 (gitignore 済) |
| `DEV_HOUSEHOLD_ID` | `dev-household-00000000` | 認証スタブ用フォールバック |
| `LLM_PROVIDER` | `anthropic` | `anthropic` \| `vertex` |
| `LLM_MODEL` | `claude-sonnet-4-6` | モデル名 (Vertex は `@日付` 付き) |
| `LLM_MAX_TOKENS` | `1200` | レスポンス上限 |
| `LLM_MOCK_MODE` | `false` | `true` で LLM をモック化（オフライン開発） |
| `ANTHROPIC_API_KEY` | - | `LLM_PROVIDER=anthropic` で必須 |
| `GOOGLE_CLOUD_PROJECT` / `VERTEX_AI_LOCATION` | - / `us-east5` | `LLM_PROVIDER=vertex` で必須 |
| `LINE_CHANNEL_SECRET` | - | LINE Bot 署名検証用チャネルシークレット (未設定なら `/api/line/webhook` が 503) |
| `LINE_CHANNEL_ACCESS_TOKEN` | - | LINE Messaging API 呼出用トークン (同上、Rich menu セットアップにも利用) |
| `ALLOWED_LINE_USER_IDS` | (空) | LINE で使ってよい人。`<userId>:<表示名>` をカンマ区切り。**空なら誰にも答えない** |
| `LINE_HOUSEHOLD_ID` | `family` | 許可した人が共有する世帯の ID |
| `BACKUP_ENABLED` | `false` | `true` で SQLite の日次バックアップを作る |
| `BACKUP_HOUR` / `BACKUP_KEEP` | `3` / `14` | バックアップの時刻 (時) / 残す世代数 |
| `BACKUP_DIR` | `<DATA_DIR>/backup` | バックアップの置き場所 |
| `INBOX_ENABLED` | `false` | `true` で `<DATA_DIR>/inbox` に置いた CSV を 1 分ごとに取り込む |
| `STALE_NOTICE_DAYS` | `35` | 取り込みがこの日数無いと LINE で一度だけ知らせる (`0` で知らせない) |
| `ANALYST_ENABLED` | `false` | `true` で、LINE のコマンドでない文を家計の質問として答える (§0.11) |
| `LLM_GATEWAY_URL` / `LLM_GATEWAY_KEY` | - | 質問に使う llm-gateway の URL と専用のキー |
| `ANALYST_BACKEND` | `gemini` | 答えるモデル。`gemini` (Vertex AI) か `claude` (定額プラン) |
| `CLAUDE_CODE_OAUTH_TOKEN` | - | `claude` のときと、レシートの読み取りに使う、定額プランのトークン |
| `RECEIPT_ENABLED` | `false` | `true` で、LINE に送られたレシートの写真を読み取って保存する |
| `RECEIPT_IMAGE_KEEP_DAYS` | `730` | レシートの写真を残す日数。読み取った品目は残る |
| `RECEIPT_STORAGE_MAX_MB` | `500` | レシートの写真の合計の上限。達したら新しい写真を受け取らない |
| `WEB_PORT` | `0` | グラフのページを受けるポート (`0` で出さない。常駐の compose では `8081`)。**ホストに出さない** |
| `WEB_ALLOWED_USERS` | (空) | ページを見てよい人の Tailscale のログイン名 (カンマ区切り)。**空なら誰にも見せない** |
| `WEB_URL` | - | ページの URL。入れると LINE の返信が短くなり「グラフで見る」ボタンが付く |
| `LINE_BOT_BASIC_ID` | - | 公式アカウントのベーシック ID。入れるとページの「LINEで答える」からトークを開ける |
| `HEALTHCHECK_PING_URL` | - | Healthchecks.io などの ping URL (任意) |
| `LIFF_ID` | - | LIFF アプリ ID (`12345-abcdefg` 形式)。未設定なら `/liff/link.html` と `/api/line/liff-login` が 503 |
| `LINE_LOGIN_CHANNEL_ID` | - | LINE Login チャネル ID (ID トークンの `aud` 検証用)。`/api/line/liff-login` 必須 |
| `ANALYTICS_ENABLED` | `true` | `false` で analytics-platform への送信を無効化 (NoOpSink) |
| `ANALYTICS_DATA_DIR` | `./data/analytics` | 業務ログ JSONL の出力先 |
| `ANALYTICS_SERVICE_NAME` | `lifeplanner-agent` | service_name (Hive パーティションキー) |
| `ANALYTICS_COMPRESS` | `false` | JSONL を gzip するか |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | - | Phoenix / Langfuse OTLP HTTP endpoint (未設定時は span 未送信、業務ログは出る) |
| `OTEL_SAMPLING_RATIO` | `1.0` | OTel サンプリング率 0.0〜1.0 |
| `ANALYTICS_STORAGE_BACKEND` | `local` | `gcs` で Cloud Run + Workload Identity 経由 GCS 連携 (Phase 5 Step 10) |
| `ANALYTICS_GCS_BUCKET` | - | `gcs` backend 時必須。`analytics-platform/terraform` の `raw_bucket` 出力値 |
| `ANALYTICS_GCS_RAW_PREFIX` | `uploaded/` | `gcs` backend 時の raw JSONL prefix |
| `ANALYTICS_GCS_PAYLOAD_PREFIX` | `payloads/` | `gcs` backend 時の大容量 payload prefix |
| `ANALYTICS_GCP_PROJECT` | (ADC から自動推論) | `gcs` backend 時の GCP project id (Workload Identity なら省略可) |
| `ANALYTICS_UPLOAD_INTERVAL_SECONDS` | `300` | 周期 upload 間隔。0 以下なら shutdown 時のみ upload |

### 0.7 LINE Bot セットアップ (Phase 3b)

1. **LINE Developers コンソール** で Messaging API チャネルを作成し、
   - `Channel secret` → `LINE_CHANNEL_SECRET`
   - `Channel access token` (長期) → `LINE_CHANNEL_ACCESS_TOKEN`
2. `.env` に上記 2 つを設定してアプリを起動
3. ローカルで動作確認する場合は ngrok 等で公開 URL を作り、
   `https://<public>/api/line/webhook` を LINE Webhook URL に登録
4. `ALLOWED_LINE_USER_IDS` に使う人の userId を入れる (LINE Developers → チャネル基本設定 →「あなたのユーザーID」)

許可リストの人は全員、`LINE_HOUSEHOLD_ID` の 1 世帯を共有する。リストに無い人と、グループ・ルームでの発言には何も答えない。

| コマンド | 動作 |
|---|---|
| (任意テキスト) | `ANALYST_ENABLED=true` なら家計の質問として答える (§0.11)。`false` なら `/help` を案内 |
| `/help` | コマンド一覧 |
| `/whoami` | 連携状態と世帯 ID を表示 |
| `/scenarios` | シナリオ一覧 |
| `/summarize <id>` | 単一シナリオの LLM 要約 |
| `/compare <id1> <id2> [...]` | シナリオ比較 (最大5件) |
| `/summary [今月\|先月\|今年\|YYYY-MM YYYY-MM]` | 月次サマリ (Phase 4 / PR 2) |
| `/networth [YYYY-MM-DD]` | 純資産 + 種別別内訳 (Phase 4 / PR 2) |
| `/anomalies [YYYY-MM]` | 3σ 異常検知 (Phase 4 / PR 2) |
| CSV ファイル送信 | 世帯に取り込み (MF ME CSV, 5MB まで)。ファイル名は変えずに送る (§0.11) |
| 「資産推移」の CSV を送信 | 資産の種類ごとの残高を取り込み (§0.11) |
| `取り込み 確定` | 取り消しが多くて止めた取り込みを反映 |

`/summarize` と `/compare` は、LLM の鍵を設定していないと模擬の文章を返す。

### 0.8 LIFF セットアップ (Phase 3b.2)

Mac mini の常駐 (§0.11) では要らない。許可リストの人は最初のメッセージで紐付き、LIFF のページは外に公開していない。

1. **LINE Developers** で LIFF アプリを作成:
   - Scope: `profile` + `openid` (ID トークン取得に openid が必須)
   - Endpoint URL: `https://<public-host>/liff/link.html`
   - `LIFF ID` を `.env` の `LIFF_ID` に設定
   - `<public-host>` を `.env` の `ALLOWED_HOSTS` に追加 (入れないと 403)
2. **LINE Login チャネル** の Channel ID を `.env` の `LINE_LOGIN_CHANNEL_ID` に設定 (ID トークンの `aud` クレーム検証に使用)
3. LIFF URL (`https://liff.line.me/<LIFF_ID>`) をユーザーに配布するか、Rich menu の「連携」ボタンに紐付ける
4. ユーザーが LIFF を開くと:
   - `liff.login()` でログイン (未ログイン時のみ)
   - `liff.getIDToken()` で ID トークン取得
   - `POST /api/line/liff-login` に送信 → 許可リストの人だけ共有の世帯へ紐付け (それ以外は 403)
   - 以降は LINE Webhook 経由でコマンドが利用可能

### 0.9 Flex Message / Rich menu

- **Flex Message**: `/scenarios` は Carousel、`/summarize` と `/compare` / `/summary` / `/networth` / `/anomalies` は Bubble で返す。
  SDK 未対応クライアントや Flex 構築失敗時は自動で plain text にフォールバックする。
- **Rich menu 登録** (1 回のセットアップ):
  ```bash
  # ドライラン (API 不要、JSON + PNG を logs/ に書き出す)
  uv run python scripts/setup_rich_menu.py --dry-run
  # 本番登録 (LINE_CHANNEL_ACCESS_TOKEN / LIFF_ID を env に設定した上で)
  uv run python scripts/setup_rich_menu.py
  ```
  ボタン構成 (PR 2 で 6 ボタンに拡張、2500x1686):
  ```
  ┌─────────────────────────────────────────┐
  │ 📊 サマリ   💰 純資産   ⚠️ 異常検知   │
  ├─────────────────────────────────────────┤
  │ 📋 シナリオ  💬 連携    ❓ ヘルプ      │
  └─────────────────────────────────────────┘
  ```
  「連携」は `LIFF_ID` が設定されていれば LIFF URL、未設定時は `/help` コマンドにフォールバック。
  カラー絵文字は Apple Color Emoji / Noto Color Emoji を自動検出。

### Phase 3b 未対応 (Phase 4 予定)

- ライフイベント接近のリマインダー
- Flex Message のインタラクティブコンポーネント (datetime picker, postback 等)
- LIFF からの CSV アップロード UI (現状は LINE のファイル添付のみ)

---

## 0.10 分析基盤 (analytics-platform) への送信情報

このエージェントは [`../analytics-platform`](../analytics-platform/) に対して、業務イベントを JSONL として書き出します。`ANALYTICS_DATA_DIR/raw/service_name=lifeplanner-agent/event_type=*/dt=YYYY-MM-DD/hour=HH/*.jsonl` に Hive パーティション形式で蓄積されます。

### 送信されるイベント種別と発火タイミング

| event_type | 発火タイミング | 主要フィールド |
|---|---|---|
| `business_event` (action=`scenario_created`) | `POST /api/scenarios` 成功時 | `name` / `has_description` |
| `business_event` (action=`scenario_simulated`) | `POST /api/scenarios/{id}/simulate` 成功時 | `horizon_years` / `total_net_worth_end` / `total_take_home` |
| `business_event` (action=`chat_completed`) | `POST /api/chat` 成功時 | `intent` / `scenario_count` / `narrative_chars` / `had_question` |
| `business_event` (action=`csv_imported`) | CSV の取り込み時 (API・LINE・inbox・確定) | `source` / `status` / `imported` / `inserted` / `updated` / `removed` |
| `business_event` (action=`asset_csv_imported`) | 「資産推移」の CSV の取り込み時 | `source` / `inserted` / `updated` / `unchanged` (日数) |
| `business_event` (action=`webhook_processed`) | `POST /api/line/webhook` 完了時 | `received` / `handled` / `duplicate` / `failed` |
| `business_event` (domain=`household_qa`、action=`answered` など) | LINE の質問に答えたとき | `outcome` / `tools` (道具の名前) / `asked` (家族に聞いたことの種類) / `llm_calls` / `rejected` / `elapsed_ms`。質問・答え・金額は入れない |
| `business_event` (action=`liff_login`) | `POST /api/line/liff-login` 成功時 | `already_linked` |
| `security_event` (check_type=`line_allowlist:*`) | 許可リストに無い人からの Webhook・LIFF ログイン | `action_taken`=`blocked`、`user_id` は userId のハッシュ |
| `llm_call` | `AnthropicLLMClient.complete` / `VertexAnthropicLLMClient.complete` ごと | `llm_provider` / `llm_model` / `input_tokens` / `output_tokens` / `cache_read_tokens` / `latency_ms` |
| `error_event` | route 内バリデーション失敗 / LINE handler 例外時 | `error_type` / `error_message` / `error_category` |

### 各イベントに共通のフィールド

すべて [`analytics_platform.observability.schemas`](../analytics-platform/analytics_platform/observability/schemas.py) で Pydantic 検証されます。共通: `event_id` / `event_timestamp` / `service_name` / `service_version` / `environment` / `trace_id` / `span_id` / `user_id` (= `household_id`) / `session_id` / `severity`。

### 送信されない情報 (プライバシー / コスト配慮)

- **ユーザー入力テキスト本体** (チャット質問文、CSV の取引内容など): 件数・件名・要約のみで、生データは送らない
- **API キー / OAuth トークン**: 一切送らない
- **LLM の raw prompt / response**: `llm_call` イベントには含めない (内訳が必要な時は OTel + Phoenix を立てて span 側で確認する)

### 突合キー

`user_id = household_id` でユーザー / 世帯軸の集計が可能。OTLP endpoint を設定して Phoenix / Langfuse を立てた場合は `trace_id` も入り、LLM トレース側との突合も可能になります。

### 動作モード切替

| `ANALYTICS_ENABLED` | 挙動 |
|---|---|
| `true` (既定) | `RotatingFileSink` で JSONL を書き出す |
| `false` | `NoOpSink` に置換、JSONL は一切書かれない (テスト用 / 緊急遮断用) |

### ローカル / GCP backend 切替 (Phase 5 Step 10)

| `ANALYTICS_STORAGE_BACKEND` | 挙動 |
|---|---|
| `local` (既定) | JSONL は `ANALYTICS_DATA_DIR/raw/` に書かれ、`LocalUploader` が定期的に `uploaded/` へ move |
| `gcs` | JSONL は同じく local FS にバッファされた後、`LocalUploader` が `GCSTransport` で `gs://${ANALYTICS_GCS_BUCKET}/${ANALYTICS_GCS_RAW_PREFIX}` に upload。大容量 payload も `GCSPayloadWriter` で直接 GCS に書く |

`gcs` 切替に必要なコード変更はゼロ。`.env` (Cloud Run なら環境変数) で:

```bash
ANALYTICS_STORAGE_BACKEND=gcs
ANALYTICS_GCS_BUCKET=analytics-raw           # terraform output raw_bucket
ANALYTICS_GCP_PROJECT=your-gcp-project       # 省略時 ADC から推論
ANALYTICS_GCS_RAW_PREFIX=uploaded/
ANALYTICS_GCS_PAYLOAD_PREFIX=payloads/
ANALYTICS_UPLOAD_INTERVAL_SECONDS=300
```

#### Cloud Run + Workload Identity デプロイ手順

```bash
# 1. analytics-platform 側で TF apply 済 + sa-uploader が作られている前提
SA="sa-uploader@${PROJECT}.iam.gserviceaccount.com"

# 2. Cloud Run service にこの SA を紐付ける
gcloud run services update lifeplanner-agent \
  --region=us-central1 --service-account="${SA}"

# 3. env を反映 (terraform output env_for_dotenv の値を流用)
gcloud run services update lifeplanner-agent --region=us-central1 \
  --update-env-vars=ANALYTICS_STORAGE_BACKEND=gcs,ANALYTICS_GCS_BUCKET=analytics-raw,ANALYTICS_GCP_PROJECT=${PROJECT}

# 4. 動作確認
#   - Cloud Logging で `[upload] cycle: uploaded=N` ログ
#   - GCS bucket に uploaded/service_name=lifeplanner-agent/... が増える
#   - BQ: SELECT COUNT(*) FROM analytics_raw.agent_events_external WHERE service_name='lifeplanner-agent'
```

`sa-uploader` には `analytics-platform/terraform/iam.tf` で raw / payloads / dead_letter bucket への `objectAdmin` が事前に紐付いている。

### 実機検証スクリプト

```bash
# 主要 API を ASGI 経由で叩いて JSONL が書かれるか検証 (デフォルトは LLM_MOCK_MODE=true)
uv run python scripts/integration_check_observability.py
# → data/_integration_check/raw/ 配下に event_type 別 JSONL が生成され、
#    末尾に件数サマリ + PASS/FAIL を表示

# 実 LLM (Anthropic) も呼んで llm_call イベントを確認したい場合
LLM_MOCK_MODE=false ANTHROPIC_API_KEY=sk-... \
  uv run python scripts/integration_check_observability.py
```

実行例 (MOCK モード、約 1 秒):
```
event_type counts:
  business_event          : 4
business_event actions: ['chat_completed', 'csv_imported', 'scenario_created', 'scenario_simulated']
PASS: 主要 4 アクション (...) 確認
```

---

## 0.11 Mac mini での常駐 (PROPOSAL-0022)

`docker-compose.local.yml` で動かす。DB は SQLite (`data/local/lifeplanner.db`)、外からは Tailscale Funnel で
`/api/line/webhook` だけが届く。家計の API は認証を持たず、`127.0.0.1:8004` に出しても同じ Mac のほかのコンテナから
届くので、常駐では閉じる (Webhook と `/health` 以外は 403)。手元から使うときだけ
`LIFEPLANNER_API_ENABLED=true make local-up-private` で開き、終わったら `make local-up` で閉じる。
開いている間も、Host が `localhost` / `127.0.0.1` 以外のリクエストは断る (ブラウザ経由で読まれるのを防ぐ)。

```bash
cp config/local.env.example config/local.env            # LINE の値と許可リスト
cp config/tailscale.env.example config/tailscale.env    # Tailscale の auth key (手順はファイルの中)

make local-up-private    # まず手元だけで起動
curl http://127.0.0.1:8004/health
make local-up            # Funnel も起動
```

LINE の値は iPhone からも入れられる ([`secret-form`](../secret-form/README.md) の `household`)。

起動したら、LINE Developers の Webhook URL に `https://lifeplanner.<tailnet>.ts.net/api/line/webhook` を登録して「検証」を押し、
「Webhook の利用」をオンにする。LINE 公式アカウント側の応答メッセージはオフにする。

| 操作 | コマンド |
|---|---|
| 停止 / ログ / 状態 | `make local-down` / `make local-logs` / `make local-ps` |
| CSV を置いて取り込む | `data/local/inbox/` に CSV を置く (1〜2 分で取り込み、結果を LINE で知らせる) |
| 今すぐバックアップ | `make backup-now` (→ `data/local/backup/`) |
| 外部 SSD へ毎日写す | `LIFEPLANNER_OFFSITE_DIR=/Volumes/<SSD>/lifeplanner make offsite-install` |

- 手元から API を使うときは、上のとおり API を開き、`X-Household-ID` に `LINE_HOUSEHOLD_ID` と同じ値 (既定 `family`) を付ける。付けないと別の世帯を見る。
- `lifeplanner.db` は起動中にホストから直接開かない。中を見るときはバックアップを開く。
- 外部 SSD へ写すのは `backup/`・`archive/`・`receipts/`。レシートの写真は、消したものを外部 SSD からも消す。
- 戻すとき: `make local-down` → 今の `lifeplanner.db` と、あれば `-wal` / `-shm` を退避 → バックアップを `data/local/lifeplanner.db` に置く → `make local-up`。

### CSV の取り込み

ME の「収入・支出詳細」の CSV を、**ファイル名を変えずに** LINE で送るか、`data/local/inbox/` に置く。同じ月を何度取り込んでもよい。

- 振替・計算対象外も含めて全行を保存し、集計のときに除く。ME で後から直した明細も、取り込み直せば反映される。
- Web 版は 1 か月ごと、iPhone アプリ版は 1 年ごと (`収入・支出詳細_2026.csv`)。どちらもそのまま使える。
- ファイル名の期間 (`_2026-04-01_2026-04-30`、年だけなら 1/1〜12/31) の中で、CSV から消えた明細は取り消す (DB には印を付けて残す)。
  期間がわからない名前のときと、読めない行があるときは、追加と更新だけ行う。
- 取り消しが 5 件を超え、かつその月の 20% を超える月があるときと、明細が 1 件も無い CSV で取り消しが出るときは、反映せずに止める。正しければ LINE で「取り込み 確定」と送る。
  正しくなければ、その期間の CSV を取り直して送る (止めていた方は捨てる)。
- 原本は `data/local/archive/` に残す。inbox のファイルは取り込めたら消し、読めなかったら `inbox/failed/` に移す。
- 35 日取り込みが無いと、LINE で一度だけ知らせる。

#### 資産推移

ME の Web 版の「資産推移」(`moneyforward.com/bs/history`) の CSV も、同じように送るか inbox に置けば、見出しで見分けて取り込む。

- 月次の CSV には過去の月末と今月の毎日の残高が入っているので、月に 1 回送れば足りる。日ごとの CSV があると、途中の急な動きも見つけられる。
- CSV にある日だけを入れ替える。合計と内訳が合わない行や途中で切れた行があれば、全体を取り込まない。
- 入っているのは資産だけで、住宅ローンなどの負債は入っていない。

### 家計の質問

「先月の食費は?」「前の月より増えたのは何?」のように、LINE でふつうの文を送ると答える。使う前に llm-gateway を用意する。

```bash
cd ../llm-gateway && make up
make household-key ENV_FILE=../lifeplanner-agent/config/local.env    # キーを書き込む (画面には出ない)
cd ../lifeplanner-agent    # config/local.env で ANALYST_ENABLED=true にしてから
make local-up
```

- コンテナからは `http://host.docker.internal:4000` で gateway を呼ぶ (Docker Desktop for Mac の前提)。
  ほかのエージェントから届かないよう、共有のネットワーク `llm-gateway-agents` には入らない。
- 質問・直近の会話 (30 分・10 往復まで) と、集計の結果・明細の一部 (日付・店名・金額・分類、最大 30 件) を、選んだモデル (Gemini か Claude) に送る。
  口座名・メモ・ME の ID は送らない。会話は DB に 30 日残して消す。
- 資産の種類ごとの残高と、家族が質問に答えた文も送る。
- 答えるモデルは `ANALYST_BACKEND` で選び、替えたら `make local-up` で作り直す。どちらも llm-gateway を通り、道具と数字の照合は同じ。
  - `gemini`: Vertex AI。使った分だけ課金される。
  - `claude`: Claude の定額プラン。質問ごとに Claude Code の CLI を 1 つ動かす (同時に 2 つまで)。普段の Claude Code と利用枠を共有し、
    枠を使い切ると答えられない。トークンは `claude setup-token` で作り、`cd ../secret-form && python3 -m secret_form household --only CLAUDE_CODE_OAUTH_TOKEN` で入れる。
    定額でも、キーの上限 (30 日 5 USD) は API 料金に換算して数えられる。
    `household-analyst` だけを許していたころのキーは、`cd ../llm-gateway && make household-key ENV_FILE=../lifeplanner-agent/config/local.env UPDATE=1` で許可を足す。
- 計算は道具 (`app/services/analyst/tools.py`) が行う。答えの数字が道具の結果に無ければ 1 回だけ書き直させ、
  それでも合わなければ集計表をそのまま送る。照合するのは数字だけで、増減の向きや原因の説明までは確かめない。
- 末尾の「調べた条件」と「データ: ◯日まで」はプログラムが付ける。取り込んでいない期間は 0 円とせず「まだ取り込まれていない」と答える。

「この 1 年で資産が減った理由は?」のように聞くと、資産の増減を収支・年金など・残り (投資の値動きなど) に分けて答える。
数字だけではわからない動きがあれば、答えの最後に 1 つだけ家族に質問する。

- 聞くのは、預金以外の資産が 1 日で 30 万円以上かつ 20% 以上減って、ほかの資産に現れていないときと、10 万円以上の未分類の入出金があるとき。
- ボタンでも文でも答えられる。答えは `household_questions` に残り、次の分析に使う (資産を売ったお金は収入から除く、など)。
  「わからない」と答えたものは、もう聞かない。質問への答えは 7 日間受け付け、答えたあと 30 分は言い直せる。
- 覚えたときは、答えの末尾に「覚えたこと」を必ず出す。ME の明細や残高は書き換えない。

### レシート

LINE でレシートの写真を送ると、店・日時・品目・合計・支払い方法を読み取って保存する。

```bash
cd ../llm-gateway && make up    # 別名 household-receipt を足したあと
make household-key ENV_FILE=../lifeplanner-agent/config/local.env UPDATE=1
cd ../lifeplanner-agent    # config/local.env で RECEIPT_ENABLED=true にしてから
make local-up
```

- 写真は、llm-gateway を通して定額プランの Claude (Anthropic) に送る。写っていれば会員番号なども送られる (DB には残さない)。
  位置情報は送る前に消す。病院・薬局のレシートは送らない。
- 品目の合計と支払いの合計がレシートの合計と合うかを、プログラムで確かめる。合わないもの・一部が切れているものは「要確認」にして、直すか撮り直すかを頼む。
- 読み取った品目と合計を、番号を付けて LINE で返す。「レシート 直す」のあと「3 258円」「3 お酒」「追加 牛乳 258円」「合計 1,200円」のように送ると直せる
  (何行でもまとめて送れる。1 行でも読めなければ、何も変えずに聞き返す)。直しを受け付けるのは、最後の直しから 1 時間。
- 直した店名・品名・分類は、同じ店のレシートで同じ文字を読んだときに次から使う (金額は使わない)。使った品の番号は返信に書く。
- 「レシート 合っています」と答えたものを正解にして、読み取りの精度を `make receipt-accuracy` で数える (件数だけを出す)。
  モデルや指示文を替えたら、`make receipt-accuracy AGAIN=10` で新しい 10 枚を読み直して比べる (定額プランの枠を使う)。
- 「レシート 未確認」で、まだ「合っています」と答えていないものの一覧と、いちばん古いものの中身を返す。答えるたびに次の 1 枚を出す。
- 税をカッコ書きにしていて外税かがわかりにくいレシートは、印字の税を足すとちょうど合計になるときだけ外税として扱う。
- カードの売上票など、品目の載っていないものは「(品目なし)」の 1 行として保存し、分類だけをボタンで聞く。答えた分類は、同じ店の次の売上票に使う。
- レシートを保存・直したときと、CSV を取り込んだときに、ME の明細とつなぐ (LLM は使わない)。
  - 支払い方法ごとの金額 (ポイントなどは除く) が同じで、日付がレシートの 1 日前〜5 日後の明細を探す。店名も合う明細が 1 つに決まれば自動でつなぐ。
  - 店名が合わない・複数あるときは、1 枚ずつボタンで聞く。家族のだれが答えてもよい。答えた店名の組は次から使う。
  - 「レシート 明細」で、つながっていないレシートの一覧を見る。45 日たっても見つからないものは「明細なし (現金など)」に分ける。
  - 間違ったつながりは「レシート 外す 番号」で外す。外した明細・「この中に無い」と答えた明細には、もうつながない。
  - 明細が ME から消えた・金額が変わった・振替や計算対象外になったときは、外して調べ直す。「要確認」のレシートはつながない。
- つながった明細は、分類別の集計 (LINE の答えとページ) だけを品目の分類に分ける。
  - 税・値引き・ポイントの分は品目に割り振り、足すと必ず明細の金額と同じにする。支出の合計・店ごとの合計・件数は変わらない。
  - ME には書き戻さないので、分類別の数字は ME の画面とずれる。分けた件数を答えの条件とページに書く。
  - 「お酒にいくら使った?」のような品目の質問は、レシートがある割合を付けて答える。
  - ページには、品目の内訳・要確認のレシート・明細なしのレシートを出す (写真は出さない)。
- 同じ店・同じ日時のレシートがもうあれば、撮り直しかを聞く。直前の 1 枚は「レシート 取り消し」で写真ごと消せる (24 時間以内)。
- 利用枠が切れているなどで読めなかった写真は、翌日から 1 日 1 回、3 回まで読み直して知らせる。
  それでも読めなかった写真は「レシート 読めない写真を消す」で消せる。
- 写真の容量: 元の写真は残さず、長い辺 1568px の白黒 WebP (1 枚 数十 KB) だけを `data/local/receipts/` に置く。
  受け取るのは 1 日 30 枚まで。合計が上限の 8 割を超えたら知らせ、上限に達するか、ディスクの空きが 5GB を切ったら受け取らない。
  期限前の写真を勝手に消すことはしない。

### グラフのページ

資産の推移・増減の要因・月ごとの収支・支出の内訳・大きい買い物を `https://lifeplanner.<tailnet>.ts.net:8443/` で見られる。
Tailscale につないだ端末のうち、`WEB_ALLOWED_USERS` に書いたログイン名の人にだけ見せる。

```bash
# config/local.env に WEB_ALLOWED_USERS と WEB_URL を書いてから
make local-up
docker compose -f docker-compose.local.yml --profile public up -d --no-deps --force-recreate tailscale    # serve の設定が変わったとき
```

- 数字は LINE の答えと同じ集計で出す。LLM は使わず、読み取りだけ。
- 見る人の確認は、Tailscale の serve が付ける `Tailscale-User-Login` で行う。serve を通らずに届くとヘッダを偽れるので、
  ページのポート (8081) はホストに出さない。8443 は Funnel (`AllowFunnel`) に入れない。
- 「大きい買い物」からは、同じ店・同じ分類・近い金額 (±10%) の支払いが 3 か月以上あるものと、
  住宅・水道光熱費・通信費・保険のうち 3 か月以上続いている分類を除く。
- `app/private_web/` は家計に依存しない土台 (本人の確認・ヘッダ・ページの登録・見た目とグラフの部品)、`app/household_page/` が家計のページ。
  ページを足すときは `Page` を作って `create_private_app` に渡す。ほかのエージェントで使うときは `private_web` を共通パッケージに移し、
  それぞれのエージェントが自分のノードで自分のページを出す。

### 評価

モデルや指示文を替えたら、架空の家計データへの 38 問で確かめる (実データは使わない。1 回 約 0.4 USD)。

```bash
LLM_GATEWAY_URL=http://127.0.0.1:4000 LLM_GATEWAY_KEY=<キー> uv run python scripts/eval_analyst.py [--only 1,5] [--verbose]
```

レシートの読み取りは、その場で描く架空のレシート 22 枚で確かめる (macOS で流す)。

```bash
LLM_GATEWAY_URL=http://127.0.0.1:4000 LLM_GATEWAY_KEY=<キー> CLAUDE_CODE_OAUTH_TOKEN=<トークン> uv run python scripts/eval_receipts.py
```

---

## 1. 関連ドキュメント

このエージェントの設計や進行中の Phase 4 ロードマップは別ファイルに分離している:

- [`docs/DESIGN.md`](docs/DESIGN.md) — システム全体設計書 (機能要件 F1〜F12 / 非機能要件 / アーキテクチャ / Roadmap / 設計判断ログ / セキュリティ / テスト戦略)
- [`docs/LINE_ROADMAP.md`](docs/LINE_ROADMAP.md) — Phase 4 の LINE 拡充 (PR 単位の中粒度ロードマップ)
- [`../docs/PROPOSALS/`](../docs/PROPOSALS/) — モノレポ共通の機能個別 ADR
  - [`0001-lifeplanner-cashflow-breakdown.md`](../docs/PROPOSALS/0001-lifeplanner-cashflow-breakdown.md) — PR #103 のバックエンド粒度向上
  - [`0022-household-finance-analyst.md`](../docs/PROPOSALS/0022-household-finance-analyst.md) — Mac mini での常駐と、LINE からの自然文の分析
- [モノレポ全体の設計テンプレート](../docs/) — `SYSTEM_DESIGN_TEMPLATE.md` / `README_TEMPLATE.md` / `PROPOSALS/TEMPLATE.md`

## 2. 免責

本システムの出力は参考値であり、税務・投資・法務の正式な助言ではない。個別の重要判断は税理士・ファイナンシャルプランナー等の専門家に相談すること。
