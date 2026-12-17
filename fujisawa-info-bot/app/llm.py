"""LLMClient ファクトリ。

`settings.llm_provider` を見て `MockLLMClient` / `VertexAnthropicLLMClient` /
`VertexGeminiLLMClient` / `GatewayLLMClient` を生成する。 本ファイルはシングルトンを保持しない
(テストでの差し替えやすさ優先)。 routes / graph 層で startup 時に 1 度だけ
生成して使い回す想定。
"""

from __future__ import annotations

from llm_client import LLMClient, MockLLMClient

from app.config import Settings


def build_llm_client(settings: Settings) -> LLMClient:
    """`settings.llm_provider` に応じて LLMClient を返す。

    - `mock`: テスト / 開発 default。 `MockLLMClient` を返す
    - `vertex_anthropic`: ADC + Vertex AI 経由 Anthropic Claude
    - `vertex_gemini`: ADC + Vertex AI 経由 Google Gemini (proposal §4.5 default)
    - `gateway`: LLM gateway (LiteLLM) の別名経由。 GCP の認証情報を持たない
    """
    if settings.llm_provider == "mock":
        return MockLLMClient()
    if settings.llm_provider == "vertex_anthropic":
        from llm_client import VertexAnthropicLLMClient

        if not settings.gcp_project_id:
            raise RuntimeError(
                "FUJISAWA_INFO_BOT_GCP_PROJECT_ID is required when llm_provider=vertex_anthropic"
            )
        return VertexAnthropicLLMClient(
            project_id=settings.gcp_project_id,
            region=settings.vertex_region,
            model=settings.anthropic_model,
            max_tokens=settings.llm_max_tokens,
        )
    if settings.llm_provider == "vertex_gemini":
        from llm_client import VertexGeminiLLMClient

        if not settings.gcp_project_id:
            raise RuntimeError(
                "FUJISAWA_INFO_BOT_GCP_PROJECT_ID is required when llm_provider=vertex_gemini"
            )
        return VertexGeminiLLMClient(
            project_id=settings.gcp_project_id,
            region=settings.vertex_region,
            model=settings.gemini_model,
            max_tokens=settings.llm_max_tokens,
        )
    if settings.llm_provider == "gateway":
        from llm_client import GatewayLLMClient

        if not settings.llm_gateway_url or not settings.llm_gateway_key:
            raise RuntimeError(
                "FUJISAWA_INFO_BOT_LLM_GATEWAY_URL / FUJISAWA_INFO_BOT_LLM_GATEWAY_KEY "
                "are required when llm_provider=gateway"
            )
        return GatewayLLMClient(
            base_url=settings.llm_gateway_url,
            api_key=settings.llm_gateway_key,
            model=settings.gateway_llm_model,
            max_tokens=settings.llm_max_tokens,
        )
    raise ValueError(f"unknown llm_provider: {settings.llm_provider}")


__all__ = ["build_llm_client"]
