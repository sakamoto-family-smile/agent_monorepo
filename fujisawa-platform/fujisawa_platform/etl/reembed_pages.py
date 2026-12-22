"""reembed_pages: 保存済みの本文から `pages.embedding` だけを作り直す Job。

埋め込みモデルを替えたときに手動で 1 回動かす (定期実行はしない)。モデルが違うベクトル同士は比べられず、
weekly_crawl は更新のないページを飛ばすので、放っておくと古いモデルのベクトルが残り続ける。
サイトへは取りに行かない。

- 途中で失敗したら新旧のベクトルが混ざった状態なので、もう一度最初から動かす
- weekly_crawl とは同時に動かさない (取り直した本文に古い本文のベクトルを付けてしまう)
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from fujisawa_platform.etl._runner import EtlRunResult, run_etl_job
from fujisawa_platform.knowledge_base import EmbeddingClient

if TYPE_CHECKING:  # pragma: no cover
    from fujisawa_platform.etl._repos.etl_runs import EtlRunsRepo

logger = logging.getLogger(__name__)

# Vertex は 1 リクエストの合計トークン数に上限があるので、長いページが続いても収まる件数にする
_BATCH_SIZE = 5
# gateway の ETL 用キーは 120 リクエスト/分まで
_INTERVAL_SEC = 0.6
_LOG_EVERY = 500


class _StoreLike(Protocol):
    """`PgvectorStore` のうち本 Job が必要とする最小 API。"""

    async def list_page_ids(self) -> list[str]: ...

    async def get_contents(self, page_ids: list[str]) -> dict[str, str]: ...

    async def update_embeddings(self, embeddings: dict[str, list[float]]) -> None: ...


async def reembed_pages(
    *,
    embedder: EmbeddingClient,
    store: _StoreLike,
    batch_size: int = _BATCH_SIZE,
    interval_sec: float = _INTERVAL_SEC,
    dry_run: bool = False,
) -> int:
    """全ページの埋め込みを作り直し、書いた件数を返す。"""
    page_ids = await store.list_page_ids()
    rows = 0
    for start in range(0, len(page_ids), batch_size):
        if start:
            await asyncio.sleep(interval_sec)
        contents = await store.get_contents(page_ids[start : start + batch_size])
        if not contents:
            continue
        vectors = embedder.embed_batch(list(contents.values()))
        if not dry_run:
            await store.update_embeddings(dict(zip(contents, vectors, strict=True)))
            rows += len(contents)
        done = min(start + batch_size, len(page_ids))
        if done % _LOG_EVERY < batch_size or done == len(page_ids):
            logger.info("reembed_pages: %d / %d", done, len(page_ids))
    return rows


async def run_reembed_pages(
    *,
    embedder: EmbeddingClient,
    store: _StoreLike,
    runs_repo: EtlRunsRepo,
    run_id: str,
    now: Callable[[], datetime] | None = None,
    dry_run: bool = False,
) -> EtlRunResult:
    """CLI のエントリポイント。`run_etl_job` で `etl_runs` に記録する。"""

    async def _job() -> EtlRunResult:
        rows = await reembed_pages(embedder=embedder, store=store, dry_run=dry_run)
        return EtlRunResult(rows_written=rows)

    return await run_etl_job(
        job_name="reembed_pages",
        run_id=run_id,
        repo=runs_repo,
        fn=_job,
        now=now,
    )


__all__ = ["reembed_pages", "run_reembed_pages"]
