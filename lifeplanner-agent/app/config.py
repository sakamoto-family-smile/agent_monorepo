import os

from dotenv import load_dotenv

load_dotenv()

_LINE_USER_ID_LENGTH = 33


class ConfigError(ValueError):
    """環境変数の形が正しくない。"""


def parse_allowed_line_users(raw: str) -> dict[str, str]:
    """`<userId>:夫,<userId>:妻` → {userId: 表示名}。表示名を省くと userId の末尾 4 文字にする。"""
    users: dict[str, str] = {}
    for item in raw.split(","):
        user_id, _, label = item.strip().partition(":")
        user_id = user_id.strip()
        if not user_id:
            continue
        if not user_id.startswith("U") or len(user_id) != _LINE_USER_ID_LENGTH:
            raise ConfigError("ALLOWED_LINE_USER_IDS の userId は U で始まる 33 文字です")
        users[user_id] = label.strip() or f"…{user_id[-4:]}"
    return users


def parse_allowed_hosts(raw: str) -> frozenset[str]:
    """API を開く宛名。手元の 2 つは常に入れ、ALLOWED_HOSTS (カンマ区切り) の分を足す。"""
    extra = {host.strip().lower() for host in raw.split(",") if host.strip()}
    return frozenset({"localhost", "127.0.0.1"} | extra)


def parse_web_users(raw: str) -> frozenset[str]:
    """グラフのページを見てよい Tailscale のログイン名 (カンマ区切り)。大文字と小文字は区別しない。"""
    return frozenset(login.strip().lower() for login in raw.split(",") if login.strip())


def parse_web_url(raw: str) -> str:
    """LINE のボタンから開くページの URL。末尾の / は取る。"""
    url = raw.strip().rstrip("/")
    if url and not url.startswith("https://"):
        raise ConfigError("WEB_URL は https:// で始まる URL です")
    return url


def _int_env(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as e:
        raise ConfigError(f"{name} は整数で指定してください") from e
    if not low <= value <= high:
        raise ConfigError(f"{name} は {low}〜{high} で指定してください")
    return value


class Settings:
    app_env: str = os.getenv("APP_ENV", "local")
    # Webhook 以外の API を開く Host (services/host_guard.py)
    allowed_hosts: frozenset[str] = parse_allowed_hosts(os.getenv("ALLOWED_HOSTS", ""))
    # false なら Webhook と /health だけを開く (Mac mini での常駐)
    household_api_enabled: bool = os.getenv("HOUSEHOLD_API_ENABLED", "true").lower() == "true"
    log_level: str = os.getenv("LOG_LEVEL", "info")

    data_dir: str = os.getenv("DATA_DIR", "data")
    mf_csv_dir: str = os.getenv("MF_CSV_DIR", "data/mf_csv")

    # Phase 3+ の拡張用（未設定でも起動可能）
    claude_code_oauth_token: str = os.getenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    brave_api_key: str = os.getenv("BRAVE_API_KEY", "")
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    # Phase 3a: LLM アドバイザー設定
    # provider: "anthropic" (Anthropic API 直呼) | "vertex" (GCP Vertex AI 経由)
    llm_provider: str = os.getenv("LLM_PROVIDER", "anthropic").lower()
    llm_model: str = os.getenv("LLM_MODEL", "claude-sonnet-4-6")
    llm_max_tokens: int = int(os.getenv("LLM_MAX_TOKENS", "1200"))
    # LLM 呼出をモック化(テスト・オフライン時)
    llm_mock_mode: bool = os.getenv("LLM_MOCK_MODE", "false").lower() == "true"
    # Vertex AI 用 (llm_provider=vertex のとき必須)
    # ADC (Application Default Credentials) を使用。ローカルは `gcloud auth application-default login`。
    gcp_project_id: str = os.getenv("GOOGLE_CLOUD_PROJECT", "")
    vertex_region: str = os.getenv("VERTEX_AI_LOCATION", "us-east5")

    # Phase 1+ DB 接続
    db_url: str = os.getenv("DB_URL", "sqlite+aiosqlite:///data/lifeplanner.db")

    # 認証スタブ（Phase 1 開発用、Phase 3 で Firebase Auth へ移行）
    dev_household_id: str = os.getenv("DEV_HOUSEHOLD_ID", "dev-household-00000000")

    # Phase 3b: LINE Bot 連携 (未設定時は webhook が 503 を返す)
    line_channel_secret: str = os.getenv("LINE_CHANNEL_SECRET", "")
    line_channel_access_token: str = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
    # Phase 3b.2: LIFF (LINE Front-end Framework) ID。
    # 未設定時は /liff/link.html と /api/line/liff-login が 503 を返す。
    line_liff_id: str = os.getenv("LIFF_ID", "")
    # LINE ID token 検証用の client_id (LINE Login チャネルの Channel ID)。
    # 未指定の場合 LIFF_CHANNEL_ID = LIFF_ID の prefix (hyphen 前) を使う慣習もあるが、
    # 明示できるように独立した env で受ける。
    line_login_channel_id: str = os.getenv("LINE_LOGIN_CHANNEL_ID", "")
    # 使ってよい LINE userId → 表示名。空なら誰にも答えない (PROPOSAL-0022)
    allowed_line_users: dict[str, str] = parse_allowed_line_users(
        os.getenv("ALLOWED_LINE_USER_IDS", "")
    )
    # 許可した人が全員で共有する世帯の ID
    line_household_id: str = os.getenv("LINE_HOUSEHOLD_ID", "").strip() or "family"

    # ── 定期処理 (日次バックアップ・死活監視)。Mac mini の local.env でだけ true にする ──
    backup_enabled: bool = os.getenv("BACKUP_ENABLED", "false").lower() == "true"
    backup_hour: int = _int_env("BACKUP_HOUR", 3, 0, 23)
    backup_keep: int = _int_env("BACKUP_KEEP", 14, 1, 365)
    # 空なら DB と同じディレクトリの backup/
    backup_dir: str = os.getenv("BACKUP_DIR", "")
    # Healthchecks.io などの ping URL。空なら ping しない
    healthcheck_ping_url: str = os.getenv("HEALTHCHECK_PING_URL", "").strip()

    # ── CSV の取り込み (PROPOSAL-0022) ──
    # true なら <DATA_DIR>/inbox/ に置いた CSV を 1 分ごとに取り込む
    inbox_enabled: bool = os.getenv("INBOX_ENABLED", "false").lower() == "true"
    # 最後の取り込みからこの日数たったら、LINE で 1 回だけ知らせる。0 なら知らせない
    stale_notice_days: int = _int_env("STALE_NOTICE_DAYS", 35, 0, 365)

    # ── LINE での自然文の質問 (PROPOSAL-0022、services/analyst/) ──
    # true なら、コマンドでない文を家計の質問として LLM gateway 経由で答える
    analyst_enabled: bool = os.getenv("ANALYST_ENABLED", "false").lower() == "true"
    llm_gateway_url: str = os.getenv("LLM_GATEWAY_URL", "").strip()
    llm_gateway_key: str = os.getenv("LLM_GATEWAY_KEY", "").strip()
    # 答えるモデル。gemini (Vertex AI) か claude (定額プラン。CLAUDE_CODE_OAUTH_TOKEN が要る)
    analyst_backend: str = os.getenv("ANALYST_BACKEND", "").strip().lower() or "gemini"
    claude_code_oauth_token: str = os.getenv("CLAUDE_CODE_OAUTH_TOKEN", "").strip()

    # ── レシートを貯める (PROPOSAL-0022 4.4.7、services/receipts/) ──
    # true なら、LINE で送られた写真を定額プランの Claude に読ませて保存する (LLM_GATEWAY_* と CLAUDE_CODE_OAUTH_TOKEN が要る)
    receipt_enabled: bool = os.getenv("RECEIPT_ENABLED", "false").lower() == "true"
    # 写真を残す日数。過ぎたら写真だけを消し、読み取った品目は残す
    receipt_image_keep_days: int = _int_env("RECEIPT_IMAGE_KEEP_DAYS", 730, 1, 3650)
    # 写真の合計の上限。達したら新しい写真を受け取らない
    receipt_storage_max_mb: int = _int_env("RECEIPT_STORAGE_MAX_MB", 500, 1, 10_000)

    # ── グラフのページ (PROPOSAL-0022 4.4.6、private_web/ と household_page/) ──
    # ページだけを受けるポート。0 なら出さない。認証は Tailscale が付けるヘッダなので、ホストには出さないこと
    web_port: int = _int_env("WEB_PORT", 0, 0, 65535)
    # 見てよい Tailscale のログイン名。空なら誰にも見せない
    web_allowed_users: frozenset[str] = parse_web_users(os.getenv("WEB_ALLOWED_USERS", ""))
    # 入れると、LINE の返信を短くして「グラフで見る」ボタンを付ける
    web_url: str = parse_web_url(os.getenv("WEB_URL", ""))
    # 公式アカウントのベーシック ID (@ から)。入れると、ページから質問の文を入れた状態でトークを開ける
    line_bot_basic_id: str = os.getenv("LINE_BOT_BASIC_ID", "").strip()

    # ── 分析基盤 (analytics-platform) 連携 ──
    analytics_enabled: bool = os.getenv("ANALYTICS_ENABLED", "true").lower() == "true"
    analytics_data_dir: str = os.getenv("ANALYTICS_DATA_DIR", "./data/analytics")
    analytics_service_name: str = os.getenv(
        "ANALYTICS_SERVICE_NAME", "lifeplanner-agent"
    )
    analytics_compress: bool = os.getenv("ANALYTICS_COMPRESS", "false").lower() == "true"
    analytics_content_inline_threshold_bytes: int = int(
        os.getenv("ANALYTICS_CONTENT_INLINE_THRESHOLD_BYTES", "8192")
    )
    otel_exporter_otlp_endpoint: str = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    otel_exporter_otlp_headers: str = os.getenv("OTEL_EXPORTER_OTLP_HEADERS", "")
    otel_sampling_ratio: float = float(os.getenv("OTEL_SAMPLING_RATIO", "1.0"))
    service_version: str = os.getenv("SERVICE_VERSION", "0.1.0")

    # ── 分析基盤 GCP backend (Phase 5 Step 10) ──
    # `local` (既定) | `gcs`。`gcs` のとき content payload と JSONL の upload 先が
    # GCS に切り替わる。残りの GCS 設定は analytics_platform.gcp_config が env から読む:
    #   ANALYTICS_GCS_BUCKET / ANALYTICS_GCS_RAW_PREFIX / ANALYTICS_GCS_PAYLOAD_PREFIX
    #   ANALYTICS_GCP_PROJECT
    analytics_storage_backend: str = os.getenv(
        "ANALYTICS_STORAGE_BACKEND", "local"
    ).lower()
    # 周期的に LocalUploader.run_once() を回す間隔 (秒)。0 以下なら定期 upload 無効。
    analytics_upload_interval_seconds: int = int(
        os.getenv("ANALYTICS_UPLOAD_INTERVAL_SECONDS", "300")
    )
    # 書込直後の file を upload しないためのヒステリシス (秒)。テストは 0。
    analytics_uploader_min_age_seconds: float = float(
        os.getenv("ANALYTICS_UPLOADER_MIN_AGE_SECONDS", "30")
    )

    @property
    def cors_origins(self) -> list[str]:
        if self.app_env == "local":
            return ["http://localhost:3000", "http://127.0.0.1:3000"]
        frontend = os.getenv("FRONTEND_URL", "")
        return [frontend] if frontend else []


settings = Settings()
