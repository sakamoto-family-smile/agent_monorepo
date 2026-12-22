"""設定 (pydantic-settings) — env / .env から読み込み。

Phase 2: LLM / KB (knowledge_base) 関連の設定を追加した。 default は全て
mock / inmemory なので、 env 何も設定しなくても CI / 開発で graph が動く。

env 名のルール:
- `env_prefix="FUJISAWA_INFO_BOT_"` + 大文字化したフィールド名 → 例: `line_channel_secret`
  フィールド → `FUJISAWA_INFO_BOT_LINE_CHANNEL_SECRET` env が読まれる。
- `alias=` は意図的に使わない: pydantic-settings v2 では `alias` を付けると
  `env_prefix` が適用されなくなり、 Cloud Run の prefix 込み env と
  mismatch する (2026-05-22 実 GCP deploy で発覚)。
"""

from __future__ import annotations

import os
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

LLMProvider = Literal["mock", "vertex_anthropic", "vertex_gemini", "gateway"]
KBStoreMode = Literal["inmemory", "pgvector"]
EmbeddingProvider = Literal["mock", "vertex", "gateway"]


class Settings(BaseSettings):
    """環境変数 / `.env` から読み込まれる設定一式。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="FUJISAWA_INFO_BOT_",
        extra="ignore",
    )

    # ── LINE Messaging API ────────────────────────────────────────────
    # ChannelSecret は HMAC-SHA256 で X-Line-Signature を検証する鍵。
    # ChannelAccessToken は Reply / Push API 呼出時の Bearer。
    # どちらかが空文字列なら `line_configured = False` で webhook は 503 を返す。
    line_channel_secret: str = Field(default="")
    line_channel_access_token: str = Field(default="")

    # ── LLM (Phase 2) ─────────────────────────────────────────────────
    # default は mock。 本番は env で vertex_anthropic に切替。
    llm_provider: LLMProvider = Field(default="mock")
    gcp_project_id: str = Field(default="")
    vertex_region: str = Field(default="us-east5")
    # Vertex AI 経由の Anthropic Claude モデル名 (例: claude-haiku-4-5@20251001)
    anthropic_model: str = Field(default="claude-haiku-4-5@20251001")
    # Vertex AI 経由の Gemini モデル名 (例: gemini-2.5-flash)
    gemini_model: str = Field(default="gemini-2.5-flash")
    # 思考するモデルでは思考の分も含む。 1024 だと回答が途中で切れることがある
    llm_max_tokens: int = Field(default=4096)

    # ── LLM gateway (PROPOSAL-0014) ───────────────────────────────────
    # llm_provider=gateway / embedding_provider=gateway のとき、 Vertex AI を
    # LiteLLM の別名経由で呼ぶ。 GCP の認証情報は gateway 側にだけ置き、 ここは
    # バーチャルキーだけを持つ。 env: FUJISAWA_INFO_BOT_LLM_GATEWAY_URL / _KEY
    llm_gateway_url: str = Field(default="")
    llm_gateway_key: str = Field(default="")
    # gateway の別名 (llm-gateway/litellm/config.yaml)
    gateway_llm_model: str = Field(default="fujisawa-answer")
    gateway_embedding_model: str = Field(default="fujisawa-embedding")

    # ── Knowledge Base (Phase 2) ──────────────────────────────────────
    kb_store_mode: KBStoreMode = Field(default="inmemory")
    embedding_provider: EmbeddingProvider = Field(default="mock")
    embedding_dim: int = Field(default=768)
    # pgvector 接続情報 (kb_store_mode=pgvector 時に必須)
    cloud_sql_host: str = Field(default="")
    cloud_sql_port: int = Field(default=5432)
    cloud_sql_user: str = Field(default="")
    cloud_sql_password: str = Field(default="")
    cloud_sql_database: str = Field(default="fujisawa_kb_db")

    # ── Feature flags ─────────────────────────────────────────────────
    # env: FUJISAWA_INFO_BOT_RAG_ENABLED / FUJISAWA_INFO_BOT_RAG_TOP_K
    rag_enabled: bool = Field(default=True)
    rag_top_k: int = Field(default=5)

    # ── API docs ──────────────────────────────────────────────────────
    # env: FUJISAWA_INFO_BOT_ENABLE_API_DOCS
    # FastAPI の /docs・/redoc・/openapi.json を公開するか。 未設定なら Cloud Run 外
    # (= ローカル開発 / CI) のときだけ公開する。 本番で一時的に見たい場合は true、
    # Cloud Run 外の本番 (Mac mini のローカル運用) では false を明示する。
    enable_api_docs: bool | None = Field(default=None)

    @property
    def running_on_cloud_run(self) -> bool:
        """Cloud Run 上で動いているか。

        本サービスには環境種別の設定値が無いため、 Cloud Run が全 revision に
        必ず注入する予約済み env `K_SERVICE` の有無で判定する。
        """
        return bool(os.environ.get("K_SERVICE"))

    @property
    def api_docs_enabled(self) -> bool:
        if self.enable_api_docs is not None:
            return self.enable_api_docs
        return not self.running_on_cloud_run

    @property
    def line_configured(self) -> bool:
        """LINE_* が両方揃っているかどうか。 未設定なら webhook handler は無効化扱い。"""
        return bool(self.line_channel_secret and self.line_channel_access_token)


settings = Settings()


__all__ = [
    "EmbeddingProvider",
    "KBStoreMode",
    "LLMProvider",
    "Settings",
    "settings",
]
