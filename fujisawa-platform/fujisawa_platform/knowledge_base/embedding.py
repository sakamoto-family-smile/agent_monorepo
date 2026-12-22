"""Embedding クライアント抽象。

driving-license-bot/app/agent/embedding.py のパターン (Protocol + Mock + Vertex)
を踏襲。本基盤の `pgvector_store` は Embedding を DI で受け取り、テストは
`MockEmbeddingClient` で deterministic にする。

Vertex AI `gemini-embedding-001` (768 dim で出力) を本番 default とする。
以前の `text-embedding-004` は英語用で、日本語だけの文がどれも同じベクトルになっていた。
ローカル (Mac mini) では LLM gateway (LiteLLM、PROPOSAL-0014) 経由の
`GatewayEmbeddingClient` で同じモデルを呼び、アプリは GCP の認証情報を持たない。
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Protocol, runtime_checkable

import httpx


@runtime_checkable
class EmbeddingClient(Protocol):
    """テキスト → 単一 embedding (list[float]) の同期 API。"""

    @property
    def dimension(self) -> int: ...

    def embed(self, text: str) -> list[float]: ...

    def embed_batch(self, texts: list[str]) -> list[list[float]]: ...


class MockEmbeddingClient:
    """テスト用の決定的 embedding クライアント。

    SHA-256 ハッシュをシードにした擬似ベクトルを返す。同じ入力 → 同じベクトル
    なので、dedup / cache テストに使える。

    L2 正規化済みなので、cosine 類似度を内積で計算できる。
    """

    def __init__(self, *, dimension: int = 768) -> None:
        if dimension < 1:
            raise ValueError(f"dimension must be >= 1, got {dimension}")
        self._dimension = dimension
        self.calls: list[str] = []

    @property
    def dimension(self) -> int:
        return self._dimension

    def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        # 32 バイトを `dimension` 個に拡張: digest を周期的に使い float に変換
        out: list[float] = []
        for i in range(self._dimension):
            byte = digest[i % len(digest)]
            # -1.0〜1.0 にマップ
            out.append((byte / 127.5) - 1.0)
        # L2 正規化
        norm = math.sqrt(sum(x * x for x in out)) or 1.0
        return [x / norm for x in out]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


class VertexEmbeddingClient:
    """Vertex AI 経由の embedding クライアント。

    認証は Workload Identity に委ね、API キーは持たない。
    本クラスは optional dep `[vertex]` extra (`google-cloud-aiplatform`) が
    必要。利用側で `pip install fujisawa-platform[vertex]` する想定。

    `gemini-embedding-001` は既定で 3072 dim を返すので、`dimension` を指定して縮める。
    """

    def __init__(
        self,
        *,
        project_id: str,
        region: str = "asia-northeast1",
        model: str = "gemini-embedding-001",
        dimension: int = 768,
    ) -> None:
        self._project_id = project_id
        self._region = region
        self._model = model
        self._dimension = dimension
        self._model_instance = None  # lazy init

    def _ensure_model(self) -> object:
        """Vertex SDK は初回呼出時のみ import + initialize (重い)。"""
        if self._model_instance is None:
            try:
                import vertexai
                from vertexai.language_models import TextEmbeddingModel
            except ImportError as err:
                raise ImportError(
                    "VertexEmbeddingClient requires `google-cloud-aiplatform`. "
                    "Install with: `uv sync --extra vertex`"
                ) from err
            vertexai.init(project=self._project_id, location=self._region)
            self._model_instance = TextEmbeddingModel.from_pretrained(self._model)
        return self._model_instance

    @property
    def dimension(self) -> int:
        return self._dimension

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        model = self._ensure_model()
        # type: ignore[attr-defined]
        responses = model.get_embeddings(  # type: ignore[attr-defined]
            texts, output_dimensionality=self._dimension
        )
        return [list(r.values) for r in responses]


class GatewayEmbeddingError(RuntimeError):
    """gateway が 2xx 以外を返した、または応答の形が想定外。"""


class GatewayEmbeddingClient:
    """LLM gateway (LiteLLM Proxy) の OpenAI 互換 `POST /v1/embeddings` を呼ぶ。

    model には gateway の別名 (既定 `fujisawa-embedding` = `vertex_ai/gemini-embedding-001`) を渡す。
    Vertex AI の認証は gateway 側にだけ置き、ここではバーチャルキーだけを持つ。
    pgvector の既存ベクトルと混ぜるため、次元が `dimension` と違えば例外にする。
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "fujisawa-embedding",
        dimension: int = 768,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required")
        if not api_key:
            raise ValueError("api_key is required")
        self._url = base_url.rstrip("/") + "/v1/embeddings"
        self._api_key = api_key
        self._model = model
        self._dimension = dimension
        self._timeout = timeout
        self._transport = transport  # テストで httpx.MockTransport を渡す

    @property
    def dimension(self) -> int:
        return self._dimension

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        data = self._post({"model": self._model, "input": texts})
        return self._parse(data, expected=len(texts))

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
            r = client.post(
                self._url,
                json=body,
                headers={"Authorization": f"Bearer {self._api_key}"},
            )
        if r.status_code >= 400:
            raise GatewayEmbeddingError(
                f"LLM gateway returned {r.status_code}: {r.text[:500]}"
            )
        try:
            data = r.json()
        except ValueError as err:
            raise GatewayEmbeddingError("LLM gateway returned non-JSON response") from err
        if not isinstance(data, dict):
            raise GatewayEmbeddingError("LLM gateway returned unexpected JSON")
        return data

    def _parse(self, data: dict[str, Any], *, expected: int) -> list[list[float]]:
        items = data.get("data")
        if not isinstance(items, list) or len(items) != expected:
            raise GatewayEmbeddingError(
                f"LLM gateway returned {len(items) if isinstance(items, list) else 0} "
                f"embeddings for {expected} inputs"
            )
        # OpenAI 互換の応答は index を持つ。順序が入れ替わっていても入力順に戻す
        ordered = sorted(items, key=lambda d: int(d.get("index", 0)))
        out: list[list[float]] = []
        for item in ordered:
            vec = item.get("embedding")
            if not isinstance(vec, list) or len(vec) != self._dimension:
                got = len(vec) if isinstance(vec, list) else "none"
                raise GatewayEmbeddingError(
                    f"embedding dimension mismatch: expected {self._dimension}, got {got}"
                )
            out.append([float(x) for x in vec])
        return out
