"""embedding client のテスト。

Vertex 実装は実 API 呼出のため CI ではテストしない (本番疎通 smoke は別途)。
本テストは Protocol 契約と MockEmbeddingClient の決定性、
GatewayEmbeddingClient の HTTP の組み立て (httpx.MockTransport) を検証する。
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from fujisawa_platform.knowledge_base.embedding import (
    EmbeddingClient,
    GatewayEmbeddingClient,
    GatewayEmbeddingError,
    MockEmbeddingClient,
)


class TestProtocol:
    def test_mock_satisfies_protocol(self) -> None:
        """MockEmbeddingClient は EmbeddingClient Protocol を満たす。"""
        client: EmbeddingClient = MockEmbeddingClient()
        assert isinstance(client, EmbeddingClient)

    def test_non_implementor_does_not_satisfy_protocol(self) -> None:
        """関係ないオブジェクトは Protocol を満たさない (runtime check が効く)。"""

        class _Unrelated:
            pass

        assert not isinstance(_Unrelated(), EmbeddingClient)


class TestMockEmbedding:
    def test_default_dimension_is_768(self) -> None:
        """default は Vertex gemini-embedding-001 と揃えて 768 dim。"""
        client = MockEmbeddingClient()
        assert client.dimension == 768

    def test_custom_dimension(self) -> None:
        client = MockEmbeddingClient(dimension=128)
        assert client.dimension == 128

    def test_returns_vector_of_correct_length(self) -> None:
        client = MockEmbeddingClient(dimension=64)
        vec = client.embed("hello")
        assert len(vec) == 64
        assert all(isinstance(x, float) for x in vec)

    def test_deterministic_same_input_same_vector(self) -> None:
        """同じ入力 → 同じベクトル (dedup テストの前提)。"""
        client = MockEmbeddingClient()
        vec1 = client.embed("藤沢保育園")
        vec2 = client.embed("藤沢保育園")
        assert vec1 == vec2

    def test_different_input_different_vector(self) -> None:
        """異なる入力 → 異なるベクトル (衝突しない、SHA-256 ベースなので確率的に)。"""
        client = MockEmbeddingClient()
        vec1 = client.embed("藤沢保育園")
        vec2 = client.embed("辻堂保育園")
        assert vec1 != vec2

    def test_normalized_to_unit_length(self) -> None:
        """L2 正規化済み (cosine = 内積 で計算できる)。"""
        client = MockEmbeddingClient()
        vec = client.embed("hello")
        norm_sq = sum(x * x for x in vec)
        # 浮動小数点誤差を許容
        assert 0.99 < norm_sq < 1.01

    def test_records_calls(self) -> None:
        """テスト用に呼び出し履歴を記録。"""
        client = MockEmbeddingClient()
        client.embed("a")
        client.embed("b")
        assert client.calls == ["a", "b"]

    def test_embed_batch(self) -> None:
        """バッチ呼出 (Phase 2.5 で Vertex 側もバッチ化する想定)。"""
        client = MockEmbeddingClient()
        vecs = client.embed_batch(["a", "b", "c"])
        assert len(vecs) == 3
        assert all(len(v) == 768 for v in vecs)


def _gateway(
    handler: Callable[[httpx.Request], httpx.Response], *, dimension: int = 3
) -> GatewayEmbeddingClient:
    return GatewayEmbeddingClient(
        base_url="http://litellm:4000/",
        api_key="sk-virtual",
        dimension=dimension,
        transport=httpx.MockTransport(handler),
    )


def _data(*vectors: list[float]) -> dict[str, object]:
    return {"object": "list", "data": [{"index": i, "embedding": v} for i, v in enumerate(vectors)]}


class TestGatewayEmbedding:
    def test_satisfies_protocol(self) -> None:
        client = _gateway(lambda r: httpx.Response(200, json=_data()))
        assert isinstance(client, EmbeddingClient)
        assert client.dimension == 3

    def test_embed_posts_openai_embeddings_request(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=_data([0.1, 0.2, 0.3]))

        vec = _gateway(handler).embed("藤沢市")

        assert vec == [0.1, 0.2, 0.3]
        assert str(seen[0].url) == "http://litellm:4000/v1/embeddings"
        assert seen[0].headers["Authorization"] == "Bearer sk-virtual"
        # task_type などは付けない (既存の VertexEmbeddingClient と同じ呼び方)
        assert json.loads(seen[0].content) == {"model": "fujisawa-embedding", "input": ["藤沢市"]}

    def test_embed_batch_restores_input_order_by_index(self) -> None:
        body = {
            "data": [
                {"index": 1, "embedding": [2.0, 2.0, 2.0]},
                {"index": 0, "embedding": [1.0, 1.0, 1.0]},
            ]
        }
        client = _gateway(lambda r: httpx.Response(200, json=body))
        assert client.embed_batch(["a", "b"]) == [[1.0, 1.0, 1.0], [2.0, 2.0, 2.0]]

    def test_embed_batch_empty_does_not_call_gateway(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("should not be called")

        assert _gateway(handler).embed_batch([]) == []

    def test_dimension_mismatch_raises(self) -> None:
        client = _gateway(lambda r: httpx.Response(200, json=_data([0.1, 0.2])))
        with pytest.raises(GatewayEmbeddingError, match="expected 3, got 2"):
            client.embed("x")

    def test_count_mismatch_raises(self) -> None:
        client = _gateway(lambda r: httpx.Response(200, json=_data()))
        with pytest.raises(GatewayEmbeddingError, match="0 embeddings for 1 inputs"):
            client.embed("x")

    def test_http_error_raises_without_leaking_key(self) -> None:
        client = _gateway(
            lambda r: httpx.Response(500, json={"error": {"message": "vertex credentials"}})
        )
        with pytest.raises(GatewayEmbeddingError, match="500") as exc_info:
            client.embed("x")
        assert "sk-virtual" not in str(exc_info.value)

    def test_constructor_requires_url_and_key(self) -> None:
        with pytest.raises(ValueError, match="base_url"):
            GatewayEmbeddingClient(base_url="", api_key="k")
        with pytest.raises(ValueError, match="api_key"):
            GatewayEmbeddingClient(base_url="http://x", api_key="")
