"""設定 (環境変数から読む)。

Mac mini では config/local.env を docker compose の env_file で backend にだけ渡す。
Cloud Run では同じ名前の環境変数を Secret Manager から注入する (PROPOSAL-0021 §3.2)。
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

DEFAULT_DATABASE_URL = "sqlite:///data/roster.db"
DEFAULT_TZ = "Asia/Tokyo"
DEFAULT_SHEET_NAME = "名簿"
DEFAULT_BACKUP_HOUR = 3
DEFAULT_BACKUP_KEEP = 14
# 論理削除した人をこの日数のあとに物理削除する (フォームから戻せるのはこの間だけ)
DEFAULT_PURGE_AFTER_DAYS = 30
DEFAULT_IMPORT_MAX_ROWS = 1000
# 写真の読み取り (PR5)。gateway のときは別名 (llm-gateway/litellm/config.yaml の roster-ocr) を呼ぶ
DEFAULT_OCR_MODEL = "claude-sonnet-5-5"
DEFAULT_OCR_GATEWAY_MODEL = "roster-ocr"
DEFAULT_OCR_TIMEOUT_SECONDS = 120


class ConfigError(ValueError):
    """環境変数の形が正しくない。"""


def parse_allowed_users(raw: str) -> dict[str, str]:
    """`<userId>:夫,<userId>:妻` → {userId: 表示名}。表示名を省くと userId の末尾 4 文字にする。"""
    users: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        user_id, _, label = item.partition(":")
        user_id = user_id.strip()
        if not user_id.startswith("U") or len(user_id) != 33:
            raise ConfigError("ALLOWED_LINE_USER_IDS の userId は U で始まる 33 文字です")
        users[user_id] = label.strip() or f"…{user_id[-4:]}"
    return users


def _bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as e:
        raise ConfigError(f"{name} は整数で指定してください") from e
    if not low <= value <= high:
        raise ConfigError(f"{name} は {low}〜{high} で指定してください")
    return value


@dataclass(frozen=True)
class Settings:
    app_env: str = "dev"
    database_url: str = DEFAULT_DATABASE_URL
    line_channel_secret: str = ""
    line_channel_access_token: str = ""
    # 許可する LINE userId → 表示名 (「夫」「妻」)。空なら誰の操作も受け付けない
    allowed_users: Mapping[str, str] = field(default_factory=dict)
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo(DEFAULT_TZ))
    # LIFF (登録・編集のフォーム)。どちらかが空ならフォームと /api/liff は 503
    liff_id: str = ""
    line_login_channel_id: str = ""
    # スプレッドシートへの書き出し (PR3)。spreadsheet id が空なら「書き出し」は設定方法を返す
    sheets_spreadsheet_id: str = ""
    sheets_sheet_name: str = DEFAULT_SHEET_NAME
    # サービスアカウントの鍵ファイル。組織のポリシーで鍵が作れないときは下の OAuth (refresh token) を使う
    google_application_credentials: str = ""
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""
    google_oauth_refresh_token: str = ""
    # 書き出し先の共有を許すアドレス (二人の Google アカウント)。サービスアカウント自身は自動で許す
    sheets_allowed_share_emails: frozenset[str] = frozenset()
    # 定期処理 (日次バックアップ・論理削除の掃除・死活監視)。Mac mini の local.env でだけ true にする
    backup_schedule_enabled: bool = False
    backup_hour: int = DEFAULT_BACKUP_HOUR
    backup_keep: int = DEFAULT_BACKUP_KEEP
    backup_dir: str = ""
    purge_after_days: int = DEFAULT_PURGE_AFTER_DAYS
    healthcheck_ping_url: str = ""
    # 1 回の取り込みの上限 (行)
    import_max_rows: int = DEFAULT_IMPORT_MAX_ROWS
    # 写真 (年賀状・封筒・名刺) からの読み取り (PR5)。既定は無効
    ocr_enabled: bool = False
    # llm-gateway (LiteLLM) の URL とバーチャルキー。URL が空なら Anthropic に直接つなぐ
    llm_gateway_url: str = ""
    llm_gateway_key: str = ""
    ocr_model: str = DEFAULT_OCR_MODEL
    ocr_gateway_model: str = DEFAULT_OCR_GATEWAY_MODEL
    ocr_timeout_seconds: int = DEFAULT_OCR_TIMEOUT_SECONDS

    @property
    def is_prod(self) -> bool:
        return self.app_env == "prod"

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def line_configured(self) -> bool:
        return bool(self.line_channel_secret and self.line_channel_access_token)

    @property
    def liff_configured(self) -> bool:
        return bool(self.liff_id and self.line_login_channel_id)

    def liff_url(self, path: str = "") -> str | None:
        """LINE の中でフォームを開く URL。path はエンドポイント URL (…/liff/form.html) の後ろに付く。"""
        return f"https://liff.line.me/{self.liff_id}{path}" if self.liff_id else None

    @property
    def sheets_configured(self) -> bool:
        has_sa = bool(self.google_application_credentials)
        has_oauth = bool(
            self.google_oauth_client_id and self.google_oauth_client_secret and self.google_oauth_refresh_token
        )
        return bool(self.sheets_spreadsheet_id) and (has_sa or has_oauth)

    @property
    def sheets_url(self) -> str:
        return f"https://docs.google.com/spreadsheets/d/{self.sheets_spreadsheet_id}/edit"

    def display_name(self, user_id: str) -> str:
        return self.allowed_users.get(user_id, "?")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        return cls(
            app_env=env.get("APP_ENV", "dev"),
            database_url=env.get("DATABASE_URL") or DEFAULT_DATABASE_URL,
            line_channel_secret=env.get("LINE_CHANNEL_SECRET", ""),
            line_channel_access_token=env.get("LINE_CHANNEL_ACCESS_TOKEN", ""),
            allowed_users=parse_allowed_users(env.get("ALLOWED_LINE_USER_IDS", "")),
            tz=ZoneInfo(env.get("TZ_NAME", DEFAULT_TZ)),
            liff_id=env.get("LIFF_ID", ""),
            line_login_channel_id=env.get("LINE_LOGIN_CHANNEL_ID", ""),
            sheets_spreadsheet_id=env.get("SHEETS_SPREADSHEET_ID", ""),
            sheets_sheet_name=env.get("SHEETS_SHEET_NAME") or DEFAULT_SHEET_NAME,
            google_application_credentials=env.get("GOOGLE_APPLICATION_CREDENTIALS", ""),
            google_oauth_client_id=env.get("GOOGLE_OAUTH_CLIENT_ID", ""),
            google_oauth_client_secret=env.get("GOOGLE_OAUTH_CLIENT_SECRET", ""),
            google_oauth_refresh_token=env.get("GOOGLE_OAUTH_REFRESH_TOKEN", ""),
            sheets_allowed_share_emails=frozenset(
                e.strip().lower() for e in env.get("SHEETS_ALLOWED_SHARE_EMAILS", "").split(",") if e.strip()
            ),
            backup_schedule_enabled=_bool(env.get("BACKUP_SCHEDULE_ENABLED", "")),
            backup_hour=_int(env, "BACKUP_HOUR", DEFAULT_BACKUP_HOUR, 0, 23),
            backup_keep=_int(env, "BACKUP_KEEP", DEFAULT_BACKUP_KEEP, 1, 365),
            backup_dir=env.get("BACKUP_DIR", ""),
            purge_after_days=_int(env, "PURGE_AFTER_DAYS", DEFAULT_PURGE_AFTER_DAYS, 1, 3650),
            healthcheck_ping_url=env.get("HEALTHCHECK_PING_URL", ""),
            import_max_rows=_int(env, "IMPORT_MAX_ROWS", DEFAULT_IMPORT_MAX_ROWS, 1, 10000),
            ocr_enabled=_bool(env.get("OCR_ENABLED", "")),
            llm_gateway_url=env.get("LLM_GATEWAY_URL", "").rstrip("/"),
            llm_gateway_key=env.get("LLM_GATEWAY_KEY", ""),
            ocr_model=env.get("OCR_MODEL") or DEFAULT_OCR_MODEL,
            ocr_gateway_model=env.get("OCR_GATEWAY_MODEL") or DEFAULT_OCR_GATEWAY_MODEL,
            ocr_timeout_seconds=_int(env, "OCR_TIMEOUT_SECONDS", DEFAULT_OCR_TIMEOUT_SECONDS, 10, 600),
        )
