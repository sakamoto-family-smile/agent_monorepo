import os
from dotenv import load_dotenv

load_dotenv()


class Settings:
    app_env: str = os.getenv("APP_ENV", "local")
    log_level: str = os.getenv("LOG_LEVEL", "info")
    claude_code_oauth_token: str = os.getenv("CLAUDE_CODE_OAUTH_TOKEN", "")

    # ── LLM の呼び出し先 (PROPOSAL-0014) ──
    # LLM_MODEL は Claude CLI が知っているモデル ID (コンテキスト長などの判断に使う)。
    # LLM_GATEWAY_URL を設定すると gateway (LiteLLM) 経由にし、モデルは別名 LLM_GATEWAY_MODEL で頼む。
    # 実際のモデルは gateway の設定が決めるので、別名の向き先を変えたら LLM_MODEL も合わせる。
    # 空なら従来どおり Anthropic に直接つなぐ。
    llm_model: str = os.getenv("LLM_MODEL", "claude-opus-4-6")
    llm_gateway_url: str = os.getenv("LLM_GATEWAY_URL", "").rstrip("/")
    llm_gateway_key: str = os.getenv("LLM_GATEWAY_KEY", "")
    llm_gateway_model: str = os.getenv("LLM_GATEWAY_MODEL", "stock-analysis")

    # Database (PROPOSAL-0011 P2-B: SQLAlchemy async)
    # 優先度: DATABASE_URL > DB_HOST/DB_USER/DB_NAME(+DB_PASSWORD)組立 > db_path(sqlite)
    #   - dev/test: sqlite+aiosqlite:///{db_path}
    #   - prod:     postgresql+asyncpg://user:pass@/db?host=/cloudsql/<conn>
    db_path: str = os.getenv("DB_PATH", "data/stock_analysis.db")
    database_url: str = os.getenv("DATABASE_URL", "")
    # Cloud SQL connector (unix socket) 用の分割指定。DATABASE_URL 未設定時に組み立てる。
    db_host: str = os.getenv("DB_HOST", "")  # 例: /cloudsql/proj:region:shared-pg
    db_user: str = os.getenv("DB_USER", "")
    db_name: str = os.getenv("DB_NAME", "")
    db_password: str = os.getenv("DB_PASSWORD", "")
    # スキーマ作成方法: true(既定/dev) は init_db で create_all + seed。
    # prod Postgres は alembic で管理するため false にし、init_db は seed のみ行う。
    db_auto_create: bool = os.getenv("DB_AUTO_CREATE", "true").lower() == "true"

    @property
    def resolved_database_url(self) -> str:
        """最終的な SQLAlchemy 非同期 URL を解決する。"""
        if self.database_url:
            return self.database_url
        if self.db_host and self.db_user and self.db_name:
            from urllib.parse import quote

            pw = quote(self.db_password, safe="")
            return (
                f"postgresql+asyncpg://{self.db_user}:{pw}"
                f"@/{self.db_name}?host={self.db_host}"
            )
        return f"sqlite+aiosqlite:///{self.db_path}"

    # Data directories
    data_dir: str = os.getenv("DATA_DIR", "data")
    charts_dir: str = os.getenv("CHARTS_DIR", "data/charts")
    reports_dir: str = os.getenv("REPORTS_DIR", "data/reports")
    cache_dir: str = os.getenv("CACHE_DIR", "data/cache")
    dictionaries_dir: str = os.getenv("DICTIONARIES_DIR", "data/dictionaries")

    # Security Platform MCP Proxy URL (empty = direct MCP)
    mcp_proxy_url: str = os.getenv("MCP_PROXY_URL", "")

    # 詳細レポート 1 件で使ってよい費用 (USD、CLI の概算)。超えたら途中で止めて失敗にする。0 なら上限なし。
    # 普段は 1〜2 USD。gateway のキーの予算とは別の、1 件の暴走を止めるための値
    analysis_max_budget_usd: float = float(os.getenv("ANALYSIS_MAX_BUDGET_USD", "3"))

    # Cache settings
    price_cache_ttl_hours: int = int(os.getenv("PRICE_CACHE_TTL_HOURS", "24"))

    # 価格予測 (モンテカルロ・ファンチャート)。統計シミュレーションであり投資助言ではない。
    forecast_enabled: bool = os.getenv("FORECAST_ENABLED", "true").lower() == "true"
    forecast_horizon_days: int = int(os.getenv("FORECAST_HORIZON_DAYS", "21"))
    # Ceiling guards the (synchronous) simulation from blocking the event loop.
    forecast_n_paths: int = min(int(os.getenv("FORECAST_N_PATHS", "2000")), 20000)
    forecast_seed: int = int(os.getenv("FORECAST_SEED", "42"))
    # 平均の対数リターンの使い方: zero / shrink (既定。0 に向けて縮める) / historical (PROPOSAL-0018)
    forecast_drift_mode: str = os.getenv("FORECAST_DRIFT_MODE", "shrink")

    # ── 評価 (PROPOSAL-0018) ──
    # llm-eval がレポートを読む内部 API のトークン。空なら内部 API を出さない
    internal_api_token: str = os.getenv("INTERNAL_API_TOKEN", "")
    # レポートに残すイメージの版 (Dockerfile の ARG CODE_VERSION)
    code_version: str = os.getenv("CODE_VERSION", "unknown")
    # 固定パネル (土曜 08:00) と再実行 (土曜 09:00)。分析は LINE に送らない (PROPOSAL-0018 §4.5)
    panel_enabled: bool = os.getenv("PANEL_ENABLED", "false").lower() == "true"
    panel_weekday: int = int(os.getenv("PANEL_WEEKDAY", "5"))  # 0=月 … 5=土
    panel_time: str = os.getenv("PANEL_TIME", "08:00")
    replay_enabled: bool = os.getenv("REPLAY_ENABLED", "false").lower() == "true"
    replay_time: str = os.getenv("REPLAY_TIME", "09:00")
    panel_path: str = os.getenv("PANEL_PATH", "data/eval/panel.json")
    # 再実行用に保存した入力の置き場所 (DATA_DIR の下)
    panel_snapshot_dir: str = os.getenv("PANEL_SNAPSHOT_DIR", "")
    # パネル・再実行・外れの要因調べで使う gateway のキー (予算を利用者の分析と分ける)。空なら LLM_GATEWAY_KEY
    panel_llm_gateway_key: str = os.getenv("PANEL_LLM_GATEWAY_KEY", "")
    # 外れの要因をニュースで調べる軽いモデル (POST /internal/news-cause)。空なら API を出さない。
    # NEWS_CAUSE_MODEL は CLI が知っているモデル ID、NEWS_CAUSE_GATEWAY_MODEL は gateway の別名
    news_cause_model: str = os.getenv("NEWS_CAUSE_MODEL", "")
    news_cause_gateway_model: str = os.getenv("NEWS_CAUSE_GATEWAY_MODEL", "stock-eval-light")

    @property
    def resolved_panel_snapshot_dir(self) -> str:
        return self.panel_snapshot_dir or os.path.join(self.data_dir, "panel")

    # Finnhub（未設定の場合はJSONユニバースのみを使用）
    finnhub_api_key: str = os.getenv("FINNHUB_API_KEY", "")

    # VertexAI settings
    vertex_ai_project: str = os.getenv("GOOGLE_CLOUD_PROJECT", "")
    vertex_ai_location: str = os.getenv("VERTEX_AI_LOCATION", "us-east5")

    # ── 分析基盤 (analytics-platform) 連携 ──
    analytics_enabled: bool = os.getenv("ANALYTICS_ENABLED", "true").lower() == "true"
    analytics_data_dir: str = os.getenv("ANALYTICS_DATA_DIR", "./data/analytics")
    analytics_service_name: str = os.getenv(
        "ANALYTICS_SERVICE_NAME", "stock-analysis-agent"
    )
    analytics_compress: bool = os.getenv("ANALYTICS_COMPRESS", "false").lower() == "true"
    analytics_content_inline_threshold_bytes: int = int(
        os.getenv("ANALYTICS_CONTENT_INLINE_THRESHOLD_BYTES", "8192")
    )
    otel_exporter_otlp_endpoint: str = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    otel_exporter_otlp_headers: str = os.getenv("OTEL_EXPORTER_OTLP_HEADERS", "")
    otel_sampling_ratio: float = float(os.getenv("OTEL_SAMPLING_RATIO", "1.0"))
    service_version: str = os.getenv("SERVICE_VERSION", "0.1.0")

    # ── 分析基盤 GCP backend (Phase 5 Step 10 / PROPOSAL-0010 P5-3) ──
    # `local` (既定) | `gcs` | `pubsub`。
    #   - local : ローカル JSONL のみ (dev)
    #   - gcs   : ローカル JSONL を LocalUploader で GCS へ転送 (案B 互換)
    #   - pubsub: イベント行を直接 Pub/Sub topic に publish (PROPOSAL-0010 入口)
    # 残りの GCS 設定は analytics_platform.gcp_config が env から読む:
    #   ANALYTICS_GCS_BUCKET / ANALYTICS_GCS_RAW_PREFIX / ANALYTICS_GCS_PAYLOAD_PREFIX
    analytics_storage_backend: str = os.getenv(
        "ANALYTICS_STORAGE_BACKEND", "local"
    ).lower()
    # backend=pubsub のとき必須。topic 短縮名 (例 "analytics-events") かフルパス
    # (projects/<p>/topics/<name>)。未設定なら local JSONL に fallback。
    analytics_pubsub_topic: str = os.getenv("ANALYTICS_PUBSUB_TOPIC", "")
    # Pub/Sub / GCS の project_id。短縮名 topic のとき必須 (未指定なら ADC 推論)。
    analytics_gcp_project: str = os.getenv("ANALYTICS_GCP_PROJECT", "")
    # 周期的に LocalUploader.run_once() を回す間隔 (秒)。0 以下なら定期 upload 無効
    # (shutdown 時のみ 1 回 upload する)。`gcs` backend のときに意味を持つ。
    analytics_upload_interval_seconds: int = int(
        os.getenv("ANALYTICS_UPLOAD_INTERVAL_SECONDS", "300")
    )
    # LocalUploader の min_age_seconds。書込直後の file を upload しないためのヒステリシス。
    # default 30 秒。テストでは 0 にすると即時 upload できる。
    analytics_uploader_min_age_seconds: float = float(
        os.getenv("ANALYTICS_UPLOADER_MIN_AGE_SECONDS", "30")
    )

    # ── LINE Bot 連携 (Phase B: stateless) ──
    # LINE Developers Console > Messaging API > 「チャネル基本設定」「Messaging API」
    # から取得。両方未設定だと /api/line/webhook は 503 を返す。
    line_channel_secret: str = os.getenv("LINE_CHANNEL_SECRET", "")
    line_channel_access_token: str = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")

    # ── PROPOSAL-0011 P1: チャート画像 / 全文レポート配信 ──
    # LINE の ImageMessage / 全文 DL リンクは HTTPS 公開 URL を要求する。
    # Cloud Run なら `https://<service>-<...>.run.app`、ローカルは ngrok の URL。
    # 末尾スラッシュ不要、空なら画像/全文 URL の生成を skip し Flex 要約のみ送る。
    public_base_url: str = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")

    # 一時 store の容量・TTL (プロセス内 LRU + TTL。再起動で消える MVP 仕様)
    image_store_max_entries: int = int(os.getenv("IMAGE_STORE_MAX_ENTRIES", "50"))
    image_store_ttl_seconds: int = int(os.getenv("IMAGE_STORE_TTL_SECONDS", "3600"))
    report_store_max_entries: int = int(os.getenv("REPORT_STORE_MAX_ENTRIES", "50"))
    report_store_ttl_seconds: int = int(os.getenv("REPORT_STORE_TTL_SECONDS", "3600"))

    # ── PROPOSAL-0011 P3-A: media (チャート/全文) 配信 backend ──
    # memory (既定): インメモリ store + public_base_url で配信 (単一 instance 用)。
    # gcs: GCS にアップロードして公開 URL を返す (worker 複数 instance 対応)。
    media_backend: str = os.getenv("MEDIA_BACKEND", "memory").lower()
    media_gcs_bucket: str = os.getenv("MEDIA_GCS_BUCKET", "")
    media_gcs_public_base: str = os.getenv(
        "MEDIA_GCS_PUBLIC_BASE", "https://storage.googleapis.com"
    ).rstrip("/")
    # gcs backend の V4 署名付き URL の有効期限 (秒)。バケットは非公開で、LINE / 本人は
    # この URL でのみ取得できる。バケットの lifecycle (1 日) に合わせて既定 24 時間。
    media_signed_url_ttl_seconds: int = int(
        os.getenv("MEDIA_SIGNED_URL_TTL_SECONDS", str(24 * 3600))
    )

    # ── PROPOSAL-0011 P3-A: Cloud Tasks 分散非同期 ──
    # true のとき webhook は分析を Cloud Tasks に enqueue し、worker run が実行する。
    # false (dev/test) のときは従来通り in-process BackgroundTasks で実行。
    tasks_enabled: bool = os.getenv("TASKS_ENABLED", "false").lower() == "true"
    # queue のフルパス: projects/<p>/locations/<loc>/queues/<name>
    tasks_queue: str = os.getenv("TASKS_QUEUE", "")
    # worker の分析エンドポイント URL (例: https://stock-analysis-worker-...run.app/api/tasks/analyze)
    tasks_worker_url: str = os.getenv("TASKS_WORKER_URL", "")
    # Cloud Tasks が OIDC token を発行する invoker SA email (worker が検証)
    tasks_invoker_sa: str = os.getenv("TASKS_INVOKER_SA", "")
    # Cloud Tasks の最大試行回数 (worker のリトライ判定に使う)
    tasks_max_attempts: int = int(os.getenv("TASKS_MAX_ATTEMPTS", "3"))

    # ── PROPOSAL-0011 P1: アクセス制御 / コスト上限 ──
    # 許可ユーザ (LINE userId) の CSV。空なら全許可 (dev)。webhook は public のため、
    # Claude Opus を濫用されないよう本番では家族の userId を必ず設定する。
    family_user_ids: str = os.getenv("FAMILY_USER_IDS", "")
    # 1 ユーザあたりの `分析` 1 日上限 (Opus コスト抑制)。0 以下で無制限。
    analyze_rate_limit_per_day: int = int(os.getenv("ANALYZE_RATE_LIMIT_PER_DAY", "20"))

    # PROPOSAL-0012: 1 ユーザーのマイリスト登録上限 (yfinance バッチ負荷抑制)
    watchlist_max_items: int = int(os.getenv("WATCHLIST_MAX_ITEMS", "30"))

    # ── PROPOSAL-0013: ローカル常駐時の運用 ──
    # in-process 実行 (TASKS_ENABLED=false) の同時分析数。GCP では Cloud Tasks の
    # max_concurrent_dispatches が上限を持つ。0 以下で無制限。
    analysis_max_concurrency: int = int(os.getenv("ANALYSIS_MAX_CONCURRENCY", "2"))

    # backend 内の定期処理。GCP (Cloud Run は複数 instance / min=0) では使わないので既定は無効。
    # ローカルでは config/local.env で有効にする。時刻は Asia/Tokyo の HH:MM。
    edinet_schedule_enabled: bool = os.getenv("EDINET_SCHEDULE_ENABLED", "false").lower() == "true"
    edinet_schedule_time: str = os.getenv("EDINET_SCHEDULE_TIME", "02:00")
    backup_enabled: bool = os.getenv("BACKUP_ENABLED", "false").lower() == "true"
    backup_time: str = os.getenv("BACKUP_TIME", "03:00")
    backup_dir: str = os.getenv("BACKUP_DIR", "data/backups")
    backup_retention_days: int = int(os.getenv("BACKUP_RETENTION_DAYS", "14"))
    health_check_enabled: bool = os.getenv("HEALTH_CHECK_ENABLED", "false").lower() == "true"
    health_check_interval_seconds: int = int(os.getenv("HEALTH_CHECK_INTERVAL_SECONDS", "300"))
    # 監視の状態が変わったときに LINE で知らせる管理者の userId (CSV)。空なら通知しない
    health_notify_user_ids: str = os.getenv("HEALTH_NOTIFY_USER_IDS", "")
    # Healthchecks.io 互換の ping 先 (例 https://hc-ping.com/<ping-key>)。空なら ping しない。
    # security-platform と同じ Ping key を共用し、slug は stock-<job> にする
    healthcheck_ping_base: str = os.getenv("HEALTHCHECK_PING_BASE", "")
    # 定期処理の最終成功時刻を残すファイル (再起動をまたいで取りこぼしを判定する)
    scheduler_state_path: str = os.getenv("SCHEDULER_STATE_PATH", "data/scheduler_state.json")

    # ── 多段の絞り込み (PROPOSAL-0020)。既定は無効 ──
    # 段 1: 日本株 約 1000 銘柄の値動きの因子の点数を、毎日 SCREEN_STAGE1_TIME (JST) に保存する。
    # ユニバースは月に 1 回、JPX の上場銘柄一覧から平均売買代金の上位 SCREEN_UNIVERSE_SIZE 銘柄を選ぶ
    screen_stage1_enabled: bool = os.getenv("SCREEN_STAGE1_ENABLED", "false").lower() == "true"
    screen_stage1_time: str = os.getenv("SCREEN_STAGE1_TIME", "20:00")
    screen_universe_size: int = int(os.getenv("SCREEN_UNIVERSE_SIZE", "1000"))
    screen_stage1_top: int = int(os.getenv("SCREEN_STAGE1_TOP", "100"))
    # 空なら stock_factors の既定 (JPX の公開 URL)
    screen_jpx_list_url: str = os.getenv("SCREEN_JPX_LIST_URL", "")
    # 段 1 の版 2 (PR3): EDINET の決算の数字の因子 (割安さ・質・業績の変化) を足す。毎晩 FUNDAMENTALS_TIME に
    # 書類一覧を FUNDAMENTALS_FROM までさかのぼって取り (1 回に FUNDAMENTALS_INDEX_DAYS 日)、ユニバースの
    # 決算の数字を 1 回に FUNDAMENTALS_MAX_DOCS 通まで読む。EDINET_API_KEY が要る
    screen_fundamentals_enabled: bool = os.getenv("SCREEN_FUNDAMENTALS_ENABLED", "false").lower() == "true"
    fundamentals_time: str = os.getenv("FUNDAMENTALS_TIME", "02:30")
    fundamentals_from: str = os.getenv("FUNDAMENTALS_FROM", "")
    fundamentals_index_days: int = int(os.getenv("FUNDAMENTALS_INDEX_DAYS", "60"))
    fundamentals_max_docs: int = int(os.getenv("FUNDAMENTALS_MAX_DOCS", "1500"))
    # 段 2 (PR4): 毎週 SCREEN_STAGE2_WEEKDAY の SCREEN_STAGE2_TIME (JST) に、直近の段 1 の上位
    # SCREEN_STAGE1_TOP と、101 位以下からランダムな対照 SCREEN_STAGE2_CONTROLS を軽い LLM で点数付けし、
    # 上位 SCREEN_STAGE2_TOP (同じ業種は 3 銘柄まで) に印を付ける。1 回に頼むのは SCREEN_STAGE2_MAX 件まで。
    # SCREEN_STAGE2_MODEL は CLI が知っているモデル ID、SCREEN_STAGE2_GATEWAY_MODEL は gateway の別名。
    # SCREEN_LLM_GATEWAY_KEY は予算を分けたキー (空なら PANEL_LLM_GATEWAY_KEY、それも空なら LLM_GATEWAY_KEY)
    screen_stage2_enabled: bool = os.getenv("SCREEN_STAGE2_ENABLED", "false").lower() == "true"
    screen_stage2_weekday: int = int(os.getenv("SCREEN_STAGE2_WEEKDAY", "5"))  # 0=月 … 5=土
    screen_stage2_time: str = os.getenv("SCREEN_STAGE2_TIME", "06:00")
    screen_stage2_max: int = int(os.getenv("SCREEN_STAGE2_MAX", "120"))
    screen_stage2_controls: int = int(os.getenv("SCREEN_STAGE2_CONTROLS", "20"))
    screen_stage2_top: int = int(os.getenv("SCREEN_STAGE2_TOP", "10"))
    screen_stage2_concurrency: int = int(os.getenv("SCREEN_STAGE2_CONCURRENCY", "2"))
    screen_stage2_model: str = os.getenv("SCREEN_STAGE2_MODEL", "claude-haiku-5-5")
    screen_stage2_gateway_model: str = os.getenv("SCREEN_STAGE2_GATEWAY_MODEL", "stock-screen")
    screen_llm_gateway_key: str = os.getenv("SCREEN_LLM_GATEWAY_KEY", "")
    # 段 3 (PR5): 毎週 SCREEN_STAGE3_WEEKDAY の SCREEN_STAGE3_TIME (JST) に、直近の段 2 の上位 SCREEN_STAGE3_TOP と、
    # 段 2 で選ばれなかった中位・下位からランダムな対照 SCREEN_STAGE3_CONTROLS を詳細レポートで分析する
    # (run_kind=funnel / funnel_control。LINE には送らない)。1 回に頼むのは SCREEN_STAGE3_MAX 件まで (費用の上限)。
    # キーはパネルと同じ PANEL_LLM_GATEWAY_KEY (予算を分けたキー)。固定パネル・再実行とは重ならないように順に流す。
    # SCREEN_STAGE3_RANK_ENABLED は、そろった 15 件を軽いモデルに 1 回で順位付けさせる (B3。段 2 のモデルとキーを使う)
    screen_stage3_enabled: bool = os.getenv("SCREEN_STAGE3_ENABLED", "false").lower() == "true"
    screen_stage3_weekday: int = int(os.getenv("SCREEN_STAGE3_WEEKDAY", "5"))  # 0=月 … 5=土
    screen_stage3_time: str = os.getenv("SCREEN_STAGE3_TIME", "10:00")
    screen_stage3_top: int = int(os.getenv("SCREEN_STAGE3_TOP", "10"))
    screen_stage3_controls: int = int(os.getenv("SCREEN_STAGE3_CONTROLS", "5"))
    screen_stage3_max: int = int(os.getenv("SCREEN_STAGE3_MAX", "15"))
    screen_stage3_rank_enabled: bool = os.getenv("SCREEN_STAGE3_RANK_ENABLED", "true").lower() == "true"
    # 詳細レポートの評価を早める (§4.5)。
    # A1: レポートに 5 営業日の判断も書かせる (プロンプトの版が変わる)
    short_verdict_enabled: bool = os.getenv("SHORT_VERDICT_ENABLED", "false").lower() == "true"
    # D: 学習の締め切りより後の期間を当時の日付で分析する (llm-eval が POST /internal/backfill で頼む)。
    # BACKFILL_MIN_AS_OF より前の基準日は断る (モデルの締め切り 2026-06 ごろ + 余裕 1 か月)
    backfill_enabled: bool = os.getenv("BACKFILL_ENABLED", "false").lower() == "true"
    backfill_min_as_of: str = os.getenv("BACKFILL_MIN_AS_OF", "2026-08-01")
    # 運用への組み込み (§4.6、PR6)。どれも既定は今までどおり。
    # SCREENER_SOURCE=scores にすると、LINE の「スクリーニング」(日本株・マイ) が保存した段 1 の点数を返す。
    # 段 1 の回が SCREENER_MAX_AGE_DAYS 日より古い・ないときは、今までどおりその場で取得する (live)
    screener_source: str = os.getenv("SCREENER_SOURCE", "live").lower()
    screener_max_age_days: int = int(os.getenv("SCREENER_MAX_AGE_DAYS", "4"))
    # 「今週の注目銘柄」を送る相手 (LINE userId の CSV)。空なら送らず、コマンドも使えない。
    # 段 3 の曜日 (SCREEN_STAGE3_WEEKDAY) の WEEKLY_PICKS_TIME (JST) に、直近の段 3 の上位を送る
    weekly_picks_user_ids: str = os.getenv("WEEKLY_PICKS_USER_IDS", "")
    weekly_picks_time: str = os.getenv("WEEKLY_PICKS_TIME", "13:00")
    # マイリストの見張り: 毎週 WATCHLIST_ALERT_WEEKDAY の WATCHLIST_ALERT_TIME (JST) に、段 1 の順位 (上位からの割合) が
    # 前週から WATCHLIST_ALERT_MOVE 以上動いた銘柄を詳細に分析して知らせる。対象は WATCHLIST_ALERT_USER_IDS の人だけ。
    # 1 人あたり週 WATCHLIST_ALERT_MAX_PER_USER 件、1 回の分析は全体で WATCHLIST_ALERT_MAX_ANALYSES 件まで
    watchlist_alert_enabled: bool = os.getenv("WATCHLIST_ALERT_ENABLED", "false").lower() == "true"
    watchlist_alert_user_ids: str = os.getenv("WATCHLIST_ALERT_USER_IDS", "")
    watchlist_alert_weekday: int = int(os.getenv("WATCHLIST_ALERT_WEEKDAY", "5"))  # 0=月 … 5=土
    watchlist_alert_time: str = os.getenv("WATCHLIST_ALERT_TIME", "07:00")
    watchlist_alert_move: float = float(os.getenv("WATCHLIST_ALERT_MOVE", "0.30"))
    watchlist_alert_max_per_user: int = int(os.getenv("WATCHLIST_ALERT_MAX_PER_USER", "3"))
    watchlist_alert_max_analyses: int = int(os.getenv("WATCHLIST_ALERT_MAX_ANALYSES", "6"))
    # 利用者の分析 (日本株) の後に、段 1 の順位と主な因子を決まった文で添える
    analysis_screen_note_enabled: bool = os.getenv("ANALYSIS_SCREEN_NOTE_ENABLED", "false").lower() == "true"

    @property
    def weekly_picks_user_id_list(self) -> list[str]:
        return [u.strip() for u in self.weekly_picks_user_ids.split(",") if u.strip()]

    @property
    def watchlist_alert_user_id_list(self) -> list[str]:
        return [u.strip() for u in self.watchlist_alert_user_ids.split(",") if u.strip()]

    @property
    def health_notify_user_id_list(self) -> list[str]:
        return [u.strip() for u in self.health_notify_user_ids.split(",") if u.strip()]

    @property
    def family_user_id_set(self) -> frozenset[str]:
        if not self.family_user_ids:
            return frozenset()
        return frozenset(
            uid.strip() for uid in self.family_user_ids.split(",") if uid.strip()
        )

    # ── EDINET 統合 (proposal 0006 Phase 1d) ──
    # EDINET API v2 で有報・四半期報告書を取得し、 Claude 分析に投入する。
    # false (既定) のとき EDINET 経路は完全に skip され、 既存の yfinance + Brave Search
    # で完結する。
    edinet_enabled: bool = os.getenv("EDINET_ENABLED", "false").lower() == "true"
    # API key は disclosure2.edinet-fsa.go.jp で無料登録
    edinet_api_key: str = os.getenv("EDINET_API_KEY", "")
    # ticker → EDINET code 解決用 CSV (公式 Edinetcode.csv)。 未設定だと resolver
    # 無しで起動するが、 collector は早期に skip する。
    edinet_code_csv_path: str = os.getenv("EDINET_CODE_CSV_PATH", "")
    # cache backend: "local" | "gcs"
    edinet_cache_backend: str = os.getenv("EDINET_CACHE_BACKEND", "local").lower()
    edinet_cache_root: str = os.getenv("EDINET_CACHE_ROOT", "./data/edinet")
    edinet_cache_gcs_bucket: str = os.getenv("EDINET_CACHE_GCS_BUCKET", "")
    edinet_cache_gcs_prefix: str = os.getenv("EDINET_CACHE_GCS_PREFIX", "edinet/")
    # 1 銘柄あたり取得する直近四半期報告書の本数
    edinet_quarterly_lookback: int = int(os.getenv("EDINET_QUARTERLY_LOOKBACK", "4"))
    # EDINET API 連続 request の最小間隔 (秒)
    edinet_min_interval_sec: float = float(os.getenv("EDINET_MIN_INTERVAL_SEC", "1.0"))
    # 最新書類検索の窓 (日)。 Phase 1d の orchestrator 直接 fetch 経路で使う。
    # Phase 1e の DB lookup ベースでは形式的 (実質ほぼ即時 lookup)
    edinet_search_window_days: int = int(os.getenv("EDINET_SEARCH_WINDOW_DAYS", "400"))
    # daily batch の rolling 窓日数。 status 系の遅延変更 (取下げ / 開示停止)
    # を捕捉するため 7 日が default (proposal §4.1)
    edinet_daily_window_days: int = int(os.getenv("EDINET_DAILY_WINDOW_DAYS", "7"))

    # XBRL parser を使って Tier 1+2 構造化数値を抽出するか (Phase 2b)。
    # true のとき edinet_collector が PDF に加えて XBRL zip も DL し parse 結果を
    # `EdinetFilingResult.financials` に格納する。 軽量 deploy で `[xbrl]` extras を
    # 入れない場合は false にする (parse は警告ログだけ出して skip)。
    edinet_enable_xbrl: bool = os.getenv("EDINET_ENABLE_XBRL", "true").lower() == "true"

    # 旧 Web フロントエンド向け API (/api/analyze, /api/reports, /api/screen,
    # /api/funds, /api/resolve-ticker) は認証を持たないため、明示的に有効化したときだけ
    # マウントする。既定はローカル開発 (APP_ENV=local) のみ有効。
    @property
    def enable_web_api(self) -> bool:
        return _env_flag("ENABLE_WEB_API", default=self.app_env == "local")

    # FastAPI の /docs・/redoc・/openapi.json。既定はローカル開発のみ公開。
    @property
    def enable_api_docs(self) -> bool:
        return _env_flag("ENABLE_API_DOCS", default=self.app_env == "local")

    @property
    def cors_origins(self):
        if self.app_env == "local":
            return ["http://localhost:3000", "http://127.0.0.1:3000"]
        return [os.getenv("FRONTEND_URL", "")]


def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() == "true"


settings = Settings()
