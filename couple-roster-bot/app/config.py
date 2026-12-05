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
        )
