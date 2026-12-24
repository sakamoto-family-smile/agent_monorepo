"""weekly_crawl_etl: 藤沢市 sitemap.xml を起点に差分 crawl する ETL Job。

実行頻度 (proposal 0003 §4.5.4 v2): 毎週日曜 03:00 JST、 Cloud Run Job として配備。

差分 crawl フロー (2026-05-21 改訂):
  [1] sitemap.xml 取得 (PoliteFetcher.fetch, GET)
  [2] parse_sitemap → list[SitemapEntry] (~7,900 URL @ 2026-05)
      + sitemap に載らない固定ページ (`extra_urls`。 図書館サイト、 library_pages.py)
      + DB にあるが sitemap から外れたページ (消えたかどうかを確かめるため)
  [3] DB から既存 URL の last_modified を一括取得 (`store.get_last_modified_map`)
  [4] 各 URL について以下を判定:
       - DB に無い URL: 「新規」 → GET 対象
       - DB に有り、 last_modified 未設定: 「不明」 → GET 対象 (保守的)
       - DB に有り、 last_modified 有り → HEAD で現サーバー値を取得し比較
           - HEAD Last-Modified > DB last_modified → GET 対象 (更新あり)
           - それ以外 → 「skip_unchanged」 → GET スキップ
  [5] GET 対象 URL を polite fetch
  [6] HTML から `<main>` 本文抽出
  [7] Vertex (or Mock) で embedding
  [8] PgvectorStore.upsert_page で Cloud SQL に upsert
  [9] 404 / 410 のページは `missing_since` に最初の日時を残し、 次の週も同じなら `pages` から消す

書き込み先テーブル: `pages`
利用先: LINE bot (proposal 0004) RAG。

差分 crawl の効果 (2026-05 計測):
- sitemap 7,906 URL × GET 3 秒/URL = 6.6 時間 (旧方式は task timeout 5400s で
  全件完走不可)
- 新方式: HEAD 7906 × 0.5s + GET <数百> × 3s ≒ 1〜1.5 時間 (定常運用時)
- 初回 / 大幅更新時は HEAD スキップ + 全件 GET、 task timeout 8 時間で吸収

設計参考: `docs/PROPOSALS/notes/fujisawa-info-bot-follow-up-2026-05-21.md`
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

import httpx
from pydantic import BaseModel, ConfigDict

from fujisawa_platform.crawler import (
    FetchResult,
    NotModified,
    PoliteFetcher,
    PoliteFetcherConfig,
    parse_sitemap,
)
from fujisawa_platform.etl._category_classifier import classify_category
from fujisawa_platform.etl._html import extract_main_text, extract_title
from fujisawa_platform.etl._runner import EtlRunResult, run_etl_job
from fujisawa_platform.knowledge_base import EmbeddingClient
from fujisawa_platform.knowledge_base.store import PageDocument

if TYPE_CHECKING:  # pragma: no cover
    from fujisawa_platform.etl._repos.etl_runs import EtlRunsRepo

logger = logging.getLogger(__name__)

# ページが消えたとみなす応答。 5xx や接続エラーは一時的な障害なので含めない
_GONE_STATUS = frozenset({404, 410})
# 最初の 404 からこの日数が過ぎても 404 なら消す。 週 1 回の実行で 2 回目に消える長さで、
# 同じ週に手動で動かし直しても消えない
_GONE_GRACE = timedelta(days=6)
# 1 回で消す上限 (知識ベースの件数に対する割合と、 小さいときの下限)。 超えたらサイトの改修や
# 障害とみなし、 1 件も消さずに警告だけ残す
_MAX_REMOVE_RATIO = 0.05
_MIN_REMOVE_LIMIT = 20


class _StoreLike(Protocol):
    """`PgvectorStore` / `InMemoryStore` のうち本 ETL が必要とする最小 API。"""

    async def upsert_page(self, page: PageDocument) -> None: ...

    async def get_last_modified_map(
        self, urls: list[str]
    ) -> dict[str, datetime | None]: ...

    async def list_urls(self) -> list[str]: ...

    async def record_missing(self, page_id: str, now: datetime) -> datetime | None: ...

    async def clear_missing(self, page_ids: list[str]) -> None: ...

    async def delete_page(self, page_id: str) -> bool: ...


class CrawlOutcome(BaseModel):
    """`crawl_and_index` の戻り値。

    `run_weekly_crawl` ラッパーがこの値を `EtlRunResult` に変換する。
    """

    model_config = ConfigDict(frozen=True)

    rows_written: int = 0
    skipped_unchanged: int = 0  # HEAD 比較で skip した URL (新方式の主要メトリクス)
    skipped_not_modified: int = 0  # GET の 304 で skip した URL (新方式では稀)
    skipped_empty: int = 0
    failed_urls: int = 0
    removed_pages: int = 0  # 消えたページとして知識ベースから外した数
    head_checks: int = 0  # HEAD を打った URL 数 (HEAD cost 計測用)
    sitemap_hash: str | None = None


async def crawl_and_index(
    *,
    sitemap_url: str,
    fetcher: PoliteFetcher,
    embedder: EmbeddingClient,
    store: _StoreLike,
    extra_urls: Sequence[str] = (),
    now: Callable[[], datetime] | None = None,
    dry_run: bool = False,
) -> CrawlOutcome:
    """sitemap → 差分判定 → GET → embed → upsert を 1 回分実行する。

    Args:
        sitemap_url: 起点 sitemap.xml の URL。
        fetcher: PoliteFetcher (consumer 側で `async with` 済のもの)。
        embedder: EmbeddingClient 実装 (本番は Vertex、 テストは Mock)。
        store: `_StoreLike` を満たす object。
        extra_urls: sitemap に載らないが取り込む URL。 sitemap の URL より先に処理する。
        now: 任意。 fetched_at の差し替え (テスト用)。
        dry_run: True の場合、 parse / HEAD は行うが store には書き込まない。

    Returns:
        CrawlOutcome (rows_written, skipped カウント, sitemap_hash, head_checks)。
    """
    _now = now or _utcnow

    sitemap_result = await fetcher.fetch(sitemap_url)
    if isinstance(sitemap_result, NotModified):
        return CrawlOutcome(sitemap_hash=None)
    sitemap_bytes = sitemap_result.text.encode("utf-8")
    sitemap_hash = _sha256(sitemap_bytes)
    entries = parse_sitemap(sitemap_bytes)
    # 重複を除く (順序は保つ)
    urls = list(
        dict.fromkeys(
            [*extra_urls, *(str(entry.url) for entry in entries), *await store.list_urls()]
        )
    )

    # DB から既知 URL の last_modified を一括取得
    db_last_modified = await store.get_last_modified_map(urls)

    rows = 0
    skipped_unchanged = 0
    skipped_304 = 0
    skipped_empty = 0
    failed = 0
    head_checks = 0
    alive_ids: list[str] = []
    gone_urls: list[str] = []

    for url_str in urls:
        page_id = _sha256(url_str.encode("utf-8"))
        db_lm = db_last_modified.get(url_str)
        needs_get, head_used = await _decide_needs_get(
            url_str=url_str,
            db_last_modified=db_lm,
            db_has_row=url_str in db_last_modified,
            fetcher=fetcher,
        )
        if head_used:
            head_checks += 1
        if not needs_get:
            skipped_unchanged += 1
            alive_ids.append(page_id)
            continue

        try:
            page_result = await fetcher.fetch(url_str)
        except httpx.HTTPError as exc:
            failed += 1
            if url_str in extra_urls:
                # 固定の URL は移動しても自動では追えないので、 気づけるように残す
                logger.warning("extra page fetch failed: %s", url_str)
            if url_str in db_last_modified and _is_gone(exc) and not dry_run:
                now_ = _now()
                missing_since = await store.record_missing(page_id, now_)
                if missing_since is not None and now_ - missing_since >= _GONE_GRACE:
                    gone_urls.append(url_str)
            continue
        alive_ids.append(page_id)

        if isinstance(page_result, NotModified):
            # 差分 crawl では If-Modified-Since を送らないため通常は起きないが、
            # 念のためカウントだけはしておく。
            skipped_304 += 1
            continue

        assert isinstance(page_result, FetchResult)
        text = extract_main_text(page_result.text)
        if not text:
            skipped_empty += 1
            continue

        page = PageDocument(
            page_id=page_id,
            url=url_str,
            title=extract_title(page_result.text),
            content=text,
            embedding=embedder.embed(text),
            category=classify_category(url_str),
            fetched_at=_now(),
            last_modified=page_result.last_modified,
        )
        if not dry_run:
            await store.upsert_page(page)
        rows += 1

    removed = 0
    if not dry_run:
        await store.clear_missing(alive_ids)
        removed = await _remove_gone_pages(gone_urls, store=store, known=len(db_last_modified))

    return CrawlOutcome(
        rows_written=rows,
        skipped_unchanged=skipped_unchanged,
        skipped_not_modified=skipped_304,
        skipped_empty=skipped_empty,
        failed_urls=failed,
        removed_pages=removed,
        head_checks=head_checks,
        sitemap_hash=sitemap_hash,
    )


def _is_gone(exc: httpx.HTTPError) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in _GONE_STATUS


async def _remove_gone_pages(urls: list[str], *, store: _StoreLike, known: int) -> int:
    """2 週続けて 404 だったページを消し、 消した数を返す。 多すぎるときは消さない。"""
    limit = max(_MIN_REMOVE_LIMIT, int(known * _MAX_REMOVE_RATIO))
    if len(urls) > limit:
        logger.warning(
            "too many gone pages, nothing removed: %d of %d (limit %d)", len(urls), known, limit
        )
        return 0
    removed = 0
    for url in urls:
        if await store.delete_page(_sha256(url.encode("utf-8"))):
            removed += 1
            logger.info("removed gone page: %s", url)
    return removed


async def _decide_needs_get(
    *,
    url_str: str,
    db_last_modified: datetime | None,
    db_has_row: bool,
    fetcher: PoliteFetcher,
) -> tuple[bool, bool]:
    """1 URL について GET が必要か判定する。 (needs_get, head_used) を返す。

    - DB に row が無い → GET 必要 (HEAD 不要)
    - DB に row 有り + last_modified None → 保守的に GET 必要 (HEAD 不要)
    - DB に row 有り + last_modified 有り → HEAD 発行して比較
        - HEAD 失敗 (4xx/5xx) → 保守的に GET 必要 (=旧データで応答するよりは新規取得を試す)
        - HEAD 成功 + サーバー側 last_modified > DB 値 → GET 必要
        - それ以外 → GET 不要
    """
    if not db_has_row:
        return True, False
    if db_last_modified is None:
        return True, False
    try:
        head = await fetcher.head(url_str)
    except (httpx.HTTPStatusError, httpx.HTTPError):
        logger.debug("HEAD failed for %s, falling back to GET", url_str)
        return True, True
    if head.last_modified is None:
        # サーバーが Last-Modified を返さない → 比較不能なので保守的に GET
        return True, True
    if head.last_modified > db_last_modified:
        return True, True
    return False, True


async def run_weekly_crawl(
    *,
    sitemap_url: str,
    fetcher_config: PoliteFetcherConfig,
    embedder: EmbeddingClient,
    store: _StoreLike,
    runs_repo: EtlRunsRepo,
    run_id: str,
    extra_urls: Sequence[str] = (),
    now: Callable[[], datetime] | None = None,
    dry_run: bool = False,
) -> EtlRunResult:
    """Cloud Run Job のエントリポイント。

    `run_etl_job` ラッパーで `etl_runs` への記録 / fail-fast / skip を統合。
    """

    async def _job() -> EtlRunResult:
        async with PoliteFetcher(fetcher_config) as fetcher:
            outcome = await crawl_and_index(
                sitemap_url=sitemap_url,
                fetcher=fetcher,
                embedder=embedder,
                store=store,
                extra_urls=extra_urls,
                now=now,
                dry_run=dry_run,
            )
        return EtlRunResult(
            rows_written=outcome.rows_written,
            source_url=sitemap_url,
            source_hash=outcome.sitemap_hash,
            status="success",
        )

    return await run_etl_job(
        job_name="weekly_crawl_etl",
        run_id=run_id,
        repo=runs_repo,
        fn=_job,
        now=now,
    )


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(UTC)


__all__ = ["CrawlOutcome", "crawl_and_index", "run_weekly_crawl"]
