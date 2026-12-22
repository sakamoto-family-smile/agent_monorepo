"""ETL Job 共通の env 駆動設定 (proposal 0003 §4.5 / §4.8)。

Cloud Run Jobs から起動される ETL 群で参照する。Secret は Secret Manager 経由で
env として渡される (Phase 4-2h の terraform で配線)。
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class EtlConfig(BaseSettings):
    """ETL Job 共通設定 (env: `FUJISAWA_ETL_*`)。"""

    model_config = SettingsConfigDict(
        env_prefix="FUJISAWA_ETL_",
        case_sensitive=False,
        extra="ignore",
    )

    # ── DB 接続 ─────────────────────────────────────────────────────
    db_host: str = Field(description="Cloud SQL Auth Proxy 経由なら 127.0.0.1")
    db_port: int = Field(default=5432, gt=0, le=65535)
    db_user: str = Field(description="etl_role を持つ DB ユーザー")
    db_password: str = Field(description="DB パスワード (Secret Manager 経由)")
    db_name: str = Field(default="fujisawa_kb_db")
    db_pool_min: int = Field(default=1, ge=0)
    db_pool_max: int = Field(default=5, ge=1)

    # ── HTTP fetcher ────────────────────────────────────────────────
    user_agent: str = Field(
        description="連絡先 URL を含むこと (例: 'fujisawa-etl/0.1 (https://...)')"
    )
    min_interval_sec: float = Field(default=3.0, ge=0.0)

    # ── Embedding ───────────────────────────────────────────────────
    embedding_provider: Literal["auto", "mock", "vertex", "gateway"] = Field(
        default="auto",
        description=(
            "'auto' は vertex_project_id の有無で vertex / mock を選ぶ (従来どおり)。"
            "'gateway' は LLM gateway (LiteLLM) の別名を呼ぶ (GCP の認証情報は持たない)"
        ),
    )
    llm_gateway_url: str = Field(
        default="",
        description="embedding_provider='gateway' のときの gateway の URL (例: http://litellm:4000)",
    )
    llm_gateway_key: str = Field(
        default="",
        description="embedding_provider='gateway' のときの LiteLLM バーチャルキー",
    )
    gateway_embedding_model: str = Field(
        default="fujisawa-embedding",
        description="gateway の埋め込みの別名 (vertex_ai/gemini-embedding-001 に向けてある)",
    )
    vertex_project_id: str | None = Field(
        default=None,
        description="None の場合は MockEmbeddingClient を使う (smoke / dry-run 用)",
    )
    vertex_location: str = Field(default="us-central1")
    embedding_model: str = Field(default="gemini-embedding-001")
    embedding_dim: int = Field(default=768, ge=1)

    # ── Job-specific URLs ───────────────────────────────────────────
    sitemap_url: str = Field(description="weekly_crawl_etl が起点とする sitemap.xml URL")
    authorized_facilities_url: str = Field(
        default="",
        description="half_yearly_facility_etl で取得する認可施設一覧 HTML URL",
    )
    unauthorized_facilities_url: str = Field(
        default="",
        description="half_yearly_facility_etl で取得する認可外施設一覧 HTML URL",
    )
    admission_pdf_url_1st: str = Field(
        default="",
        description="biyearly_admission_etl の 1 次入所結果 PDF URL",
    )
    admission_pdf_url_2nd: str = Field(
        default="",
        description="biyearly_admission_etl の 2 次入所結果 PDF URL",
    )
    admission_year: int = Field(
        default=2026,
        description="biyearly_admission_etl で処理する年度 (西暦、令和年度+2018)",
    )
    vacancy_pdf_url: str = Field(
        default="",
        description="monthly_vacancy_etl の空き状況 PDF URL",
    )
    application_pdf_url: str = Field(
        default="",
        description="monthly_vacancy_etl の申込状況 PDF URL",
    )
    vacancy_year_month: str = Field(
        default="",
        description="monthly_vacancy_etl の対象年月 ('YYYY-MM' 形式)",
    )
    navi_pdf_url: str = Field(
        default="",
        description="yearly_navi_etl の申込ナビ PDF URL",
    )
    navi_year: int = Field(
        default=2026,
        description="yearly_navi_etl の対象年度 (西暦)",
    )

    # ── PDF archive (proposal §4.5 line 204) ─────────────────────────
    pdf_archive_backend: str = Field(
        default="null",
        description="'gcs' (本番) / 'local' (smoke / dry-run) / 'null' (アーカイブ無効)",
    )
    pdf_archive_bucket: str = Field(
        default="fujisawa-pdf-archive",
        description="GcsArchive のバケット名 (pdf_archive_backend='gcs' のときのみ参照)",
    )
    pdf_archive_local_root: str = Field(
        # dev / smoke 用の default。本番では FUJISAWA_ETL_PDF_ARCHIVE_LOCAL_ROOT で override する。
        default="/tmp/fujisawa-pdf-archive",  # nosec B108
        description="LocalArchive のルートディレクトリ (pdf_archive_backend='local' のときのみ参照)",
    )

    # ── Job 個別 enable フラグ (Phase 0 で段階導入するため) ──────────
    weekly_crawl_enabled: bool = Field(default=True)
    monthly_vacancy_enabled: bool = Field(default=True)
    monthly_stats_compute_enabled: bool = Field(default=True)
    half_yearly_facility_enabled: bool = Field(default=True)
    yearly_navi_enabled: bool = Field(default=True)
    biyearly_admission_enabled: bool = Field(default=True)
    reembed_pages_enabled: bool = Field(default=True)  # 手動でだけ動かす
    wayback_backfill_enabled: bool = Field(default=False)  # 一度きり、明示 ON

    @field_validator("user_agent")
    @classmethod
    def _user_agent_required(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("user_agent must be non-empty")
        return v

    @field_validator("db_password")
    @classmethod
    def _db_password_required(cls, v: str) -> str:
        if not v:
            raise ValueError("db_password must be non-empty")
        return v


__all__ = ["EtlConfig"]
