"""Application configuration loaded from .env and environment variables."""
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / "config" / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = f"sqlite+aiosqlite:///{BASE_DIR}/data/security.db"

    # API Keys
    nvd_api_key: str = ""  # Required for full NVD rate limits (50 req/30s vs 5 req/30s)
    github_token: str = ""
    anthropic_api_key: str = ""
    vertex_ai_project: str = ""   # GCP project ID for Vertex AI
    vertex_ai_location: str = "us-central1"  # Vertex AI region
    llm_provider: str = ""  # "claude" | "gemini" | "" (auto-detect)

    # Notifications
    slack_webhook_url: str = ""

    # LINE Messaging API (Bot channel) — used by src/notifier/line.py
    line_channel_secret: str = ""
    line_channel_access_token: str = ""
    line_user_ids: str = ""  # CSV of LINE userId (recipients of push notifications)

    # LINE Notify (DEPRECATED — サービスは 2025/03/31 に終了)。
    # 後方互換のため設定自体は残し、notifier 側で deprecation 警告を出す。
    line_notify_token: str = ""

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    notification_email: str = ""

    # Server settings — コンテナ / dev サーバで全 interface にバインドするのが
    # 既定値 (本番は env で上書き or リバースプロキシ前提)。bandit B104 は
    # 意図的なので nosec で明示的に抑止する。
    dashboard_host: str = "0.0.0.0"  # nosec B104
    dashboard_port: int = 8000
    proxy_host: str = "0.0.0.0"  # nosec B104
    proxy_port: int = 8080

    # ── 脆弱性対応 (A1 intel / A2 detection / B remediation) ──────────────
    # 生データ・運用 DB (SQLite)・分析 DB (DuckDB)・イベントログの置き場所。
    data_dir: Path = BASE_DIR / "data"

    # A1: 情報源
    osv_base_url: str = "https://osv-vulnerabilities.storage.googleapis.com"
    osv_ecosystems: str = ""  # CSV。空なら ecosystems.txt の全エコシステム
    osv_full_refresh_days: int = 7  # 全量ダンプの再取得間隔
    osv_incremental_max_records: int = 3000  # 超えたら該当エコシステムを全量取得に切替
    osv_raw_full_snapshots_kept: int = 2  # data/raw/osv の全量スナップショット保持数
    raw_retention_days: int = 30  # KEV・EPSS・OSV 差分の生データ保持日数 (全量は世代数で管理)
    min_free_disk_gb: float = 10.0  # data/ の空きがこれを下回ったら大きな取得を止める (0 で無効)
    healthcheck_ping_base: str = ""  # 例: https://hc-ping.com/<ping-key>。空なら ping しない
    kev_url: str = (
        "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
    )
    epss_url: str = "https://epss.empiricalsecurity.com/epss_scores-current.csv.gz"
    epss_event_delta: float = 0.1  # この幅以上の上昇で advisory.changed を出す
    http_timeout_seconds: float = 60.0
    # L4: 注意喚起・公式の告知・調査会社のフィード (イメージに焼き込む)
    feeds_path: Path = BASE_DIR / "config" / "feeds.yaml"

    # A2: 照合の入力。コンテナではモノレポを読み取り専用で /repo にマウントする
    repo_dir: Path = BASE_DIR.parent
    services_path: Path = BASE_DIR / "config" / "services.yaml"
    detection_scan_interval_minutes: int = 60
    # A2: 本番イメージの SBOM (make detection-images はホストで gcloud と docker を使う)
    gcp_project: str = ""  # 空なら gcloud の既定のプロジェクト
    syft_image: str = (  # ダイジェストで固定する (タグの付け替えで中身が変わらないように)
        "anchore/syft:v1.54.1-nonroot"
        "@sha256:253a86a52d9ba12a4b5e4a2919edbadddfffc46c2d9c37856dcedc89ae6cd5c0"
    )
    image_sbom_max_age_days: int = 7  # これより古い SBOM は照合時に警告する
    # A2: 開発 PC のツール一覧 (make detection-host はホストで実行。launchd で 1 日 1 回)
    host_id: str = ""  # 空ならホスト名から作る
    host_inventory_roots: str = "~/development"  # CSV。この下の .mcp.json を探す
    host_inventory_max_age_hours: int = 48  # これより古い一覧は「収集が止まっている」と通知する (1 日 1 回なので 1 回の取りこぼしは許す)
    host_history_days: int = 90  # 過去に入っていた版も、悪性パッケージとはこの日数ぶん照合する
    # Mac の状態の収集 (make host-check はホストで実行。launchd で 1 時間ごと)
    hostcheck_max_age_hours: int = 3  # 最後の収集がこれより古いと「止まっている」とみなす
    host_snapshot_retention_days: int = 30

    # 通知 (notify サービス)。LINE は line_channel_access_token / line_user_ids を使う。
    # 認証情報は config/notify.env から notify コンテナにだけ渡す
    github_issues_repo: str = ""  # 例: owner/security-findings (private リポジトリにする)
    github_issues_token: str = ""  # そのリポジトリの Issues に書ける fine-grained token
    notify_issue_min_priority: str = "P3"  # この優先度までを Issue にする
    notify_digest_hour: int = 9  # 日次まとめを送る時刻 (notify_timezone の時)
    notify_timezone: str = "Asia/Tokyo"
    # 重大ニュース (PROPOSAL-0015)。日次まとめの後に LINE で送る
    news_daily_enabled: bool = False
    news_daily_limit: int = 8  # 載せる記事の数 (同じ CVE の記事は 1 件に数える)
    news_path: Path = BASE_DIR / "config" / "news.yaml"  # 使っている技術 (イメージに焼き込む)
    news_weekly_enabled: bool = False  # 月曜に前の週の分を GitHub Issue にする (GITHUB_ISSUES_* が要る)

    # B 自動改修 (remediation サービス)。トークンは config/remediation.env から remediation コンテナにだけ渡す
    remediation_repo: str = "sakamoto-family-smile/agent_monorepo"  # owner/repo
    remediation_branch: str = "main"
    remediation_github_token: str = ""  # fine-grained PAT (対象リポジトリだけ)
    # origin/main の写し (data/remediation/main)。detection はこれを照合する
    remediation_mirror_interval_minutes: int = 10
    remediation_mirror_max_mb: int = 200  # tarball の上限 (超えたら取り込まない)
    # 依存の更新 PR。false のあいだは差分検査まで行い、PR は作らない (dry_run)
    remediation_open_prs: bool = False
    remediation_min_priority: str = "P3"  # この優先度までの Finding を直す (P1 は自動マージせず人がマージする)
    remediation_plan_interval_minutes: int = 60
    remediation_token_warn_days: int = 30  # トークンの期限がこれを切ったら知らせる
    # updater (隔離した更新役) の外への通信は egress プロキシ経由でここだけ
    remediation_egress_allow: str = "pypi.org,files.pythonhosted.org"

    # 分析 DB (DuckDB) の再構築間隔
    analytics_interval_minutes: int = 60


settings = Settings()
