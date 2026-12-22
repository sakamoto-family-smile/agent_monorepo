"""reembed_pages (埋め込みだけの作り直し) のテスト。"""

from __future__ import annotations

import pytest

from fujisawa_platform.etl.reembed_pages import reembed_pages
from fujisawa_platform.knowledge_base import MockEmbeddingClient


class _Store:
    def __init__(self, contents: dict[str, str]) -> None:
        self.contents = contents
        self.updated: dict[str, list[float]] = {}

    async def list_page_ids(self) -> list[str]:
        return ["gone", *self.contents]  # 一覧を取った後に消えたページも混ぜる

    async def get_contents(self, page_ids: list[str]) -> dict[str, str]:
        return {i: self.contents[i] for i in page_ids if i in self.contents}

    async def update_embeddings(self, embeddings: dict[str, list[float]]) -> None:
        self.updated.update(embeddings)


@pytest.mark.asyncio
async def test_reembeds_every_page_from_its_own_content() -> None:
    store = _Store({f"p{i}": f"本文 {i}" for i in range(7)})
    embedder = MockEmbeddingClient()

    rows = await reembed_pages(embedder=embedder, store=store, batch_size=3, interval_sec=0)

    assert rows == 7
    assert store.updated == {i: embedder.embed(c) for i, c in store.contents.items()}


@pytest.mark.asyncio
async def test_dry_run_does_not_write() -> None:
    store = _Store({"p": "本文"})

    rows = await reembed_pages(
        embedder=MockEmbeddingClient(), store=store, interval_sec=0, dry_run=True
    )

    assert rows == 0
    assert store.updated == {}
