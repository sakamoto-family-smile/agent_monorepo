"""段 1: 日本株 約 1000 銘柄の値動きの因子の点数を、毎日の引け後に保存する (PROPOSAL-0020 §4.1)。

- ユニバースは月に 1 回作る。JPX の上場銘柄一覧からプライム・スタンダード・グロースの内国株式を取り、
  20 営業日の平均売買代金の上位 ``screen_universe_size`` 銘柄にする (版は ``YYYY-MM``)。
- 毎日、ユニバースの約 1 年 2 か月分の日足を取り、因子と点数を計算して、上位
  ``screen_stage1_top`` 銘柄 (同じ業種は 15 銘柄まで) に印を付けて保存する。
- 同じ基準日の回がもうあれば何もしない (再起動や再試行で二重に保存しない)。
- ``SCREEN_FUNDAMENTALS_ENABLED`` なら版 ``s1-v2``: 値動きの因子に、EDINET の決算の数字の因子
  (割安さ・質・業績の変化) を足す。数字は基準日の前日までに提出された書類だけを使う。

計算は stock-factors の純粋な関数を使い、llm-eval の過去の検証と同じにする。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd
from stock_factors import (
    FACTOR_NAMES,
    FACTOR_NAMES_V2,
    FUNDAMENTAL_FACTORS,
    SIZE,
    VERSION,
    VERSION_V2,
    clean_closes,
    compute_factors,
    compute_fundamental_factors,
    latest_filings,
    read_jpx_list,
    score_factors,
    select_by_trading_value,
    select_top,
    split_factor_since,
)
from stock_factors.fetch import Downloader, download_bars
from stock_factors.universe import JPX_LIST_URL

import config
from services import fundamentals_repo, screening_repo

logger = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")
STAGE = 1
# 上位 100 では同じ業種を 15 銘柄まで (PROPOSAL-0020 §3.2)
TOP_PER_SECTOR = 15
# 因子に要る約 253 営業日を、休場日を見込んで暦日で取る
HISTORY_DAYS = 430
# ユニバースを作るときの売買代金の窓 (20 営業日) を暦日で取る
UNIVERSE_DAYS = 40
# 版 2 で、決算の数字がユニバースのこれより少ない銘柄にしかなければ警告する (取り込みの途中など)
MIN_FUNDAMENTAL_COVERAGE = 0.8
# 基準日とみなすには、ユニバースの半分以上の終値がそろっていること
MIN_COVERAGE = 0.5

FetchList = Callable[[], Awaitable[bytes]]


async def fetch_jpx_list(url: str | None = None) -> bytes:
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        resp = await client.get(url or config.settings.screen_jpx_list_url or JPX_LIST_URL)
        resp.raise_for_status()
        return resp.content


async def refresh_universe(
    version: str, today: date, *, fetch_list: FetchList, download: Downloader | None
) -> list[dict[str, Any]]:
    """JPX の一覧と直近の売買代金から、``version`` のユニバースを作って保存する。"""
    as_of, listings = read_jpx_list(await fetch_list())
    if not listings:
        raise RuntimeError("JPX の上場銘柄一覧から内国株式を読み取れませんでした")
    by_ticker = {x.ticker: x for x in listings}
    close, volume = await asyncio.to_thread(
        download_bars, list(by_ticker), today - timedelta(days=UNIVERSE_DAYS), today, download=download
    )
    if close.empty:
        raise RuntimeError("ユニバースを作るための株価を取得できませんでした")
    value = select_by_trading_value(clean_closes(close), volume, n=config.settings.screen_universe_size)
    members = [
        {
            "ticker": t,
            "code": by_ticker[t].code,
            "name": by_ticker[t].name,
            "market": by_ticker[t].market,
            "sector33": by_ticker[t].sector33,
            "sector17": by_ticker[t].sector17,
            "avg_trading_value": float(v),
            "value_rank": i + 1,
        }
        for i, (t, v) in enumerate(value.items())
    ]
    await screening_repo.save_universe(version, as_of.isoformat() if as_of else None, members)
    logger.info("screen universe %s: %d of %d listings", version, len(members), len(listings))
    return members


def base_date_of(close: pd.DataFrame) -> pd.Timestamp | None:
    """ユニバースの半分以上の終値がそろった最後の日。"""
    coverage = close.notna().mean(axis=1)
    ok = coverage[coverage >= MIN_COVERAGE]
    return ok.index[-1] if len(ok) else None


def fundamental_factors(
    filings: pd.DataFrame, close: pd.DataFrame, splits: pd.DataFrame | None, base: pd.Timestamp
) -> pd.DataFrame:
    """基準日の決算の因子と規模。終値は基準日の値 (調整後の終値の最終日 = その日の値) を使う。"""
    latest = latest_filings(filings, base)
    since = pd.to_datetime(latest["submit_date"]) if len(latest) else pd.Series(dtype="datetime64[ns]")
    split = split_factor_since(splits, since) if splits is not None else None
    price = close.ffill(limit=5).iloc[-1]
    return compute_fundamental_factors(latest, price, split)


def build_scores(
    close: pd.DataFrame,
    volume: pd.DataFrame,
    members: list[dict[str, Any]],
    top_n: int,
    fundamentals: pd.DataFrame | None = None,
) -> list[dict[str, Any]]:
    """因子・点数・上位の印を、ユニバースの全銘柄について作る (点数を付けられない銘柄も残す)。

    ``fundamentals`` (``fundamental_factors`` の結果) を渡すと版 2 の因子で点数を付ける。
    """
    tickers = [m["ticker"] for m in members]
    sectors = pd.Series({m["ticker"]: m.get("sector33") or "不明" for m in members})
    close = clean_closes(close.reindex(columns=tickers))
    volume = volume.reindex(index=close.index, columns=tickers)
    factors = compute_factors(close, volume)
    names: tuple[str, ...] = FACTOR_NAMES
    if fundamentals is not None:
        factors = pd.concat([factors, fundamentals.reindex(factors.index)[[*FUNDAMENTAL_FACTORS, SIZE]]], axis=1)
        names = FACTOR_NAMES_V2
    # 版 2 は決算の数字のない因子を中立の順位で埋める (値動きの因子だけで上位に浮かないように)
    neutral = FUNDAMENTAL_FACTORS if fundamentals is not None else ()
    scored = score_factors(factors[list(names)], sectors, neutral=neutral)
    selected = set(select_top(scored["score"], sectors, n=top_n, per_sector=TOP_PER_SECTOR))
    out = []
    for t in tickers:
        score = scored.at[t, "score"]
        rank = scored.at[t, "rank"]
        raw = factors.loc[t]
        out.append(
            {
                "ticker": t,
                "score": None if pd.isna(score) else float(score),
                "rank": None if pd.isna(score) else int(rank),
                "selected": t in selected,
                "control": False,
                "sector33": sectors[t],
                "factors": {
                    **{
                        name: (None if pd.isna(raw[name]) else round(float(raw[name]), 6))
                        for name in (names if fundamentals is None else (*names, SIZE))
                    },
                    # 版 2 だけ、値のあった因子の数 (決算の数字が欠けて中立で埋めた銘柄を見分ける)
                    **({} if fundamentals is None else {"n_factors": int(scored.at[t, "n_factors"])}),
                },
            }
        )
    return out


async def run_stage1(
    today: date | None = None,
    *,
    fetch_list: FetchList | None = None,
    download: Downloader | None = None,
) -> dict[str, Any]:
    """段 1 を 1 回流す。結果の要約を返す。"""
    today = today or datetime.now(JST).date()
    version = f"{today:%Y-%m}"
    members = await screening_repo.load_universe(version)
    if not members:
        members = await refresh_universe(
            version, today, fetch_list=fetch_list or fetch_jpx_list, download=download
        )
    tickers = [m["ticker"] for m in members]
    use_fundamentals = config.settings.screen_fundamentals_enabled
    version_tag = VERSION_V2 if use_fundamentals else VERSION
    fields = ("Close", "Volume", "Stock Splits") if use_fundamentals else ("Close", "Volume")
    frames = await asyncio.to_thread(
        download_bars, tickers, today - timedelta(days=HISTORY_DAYS), today, fields=fields, download=download
    )
    close, volume = frames[0], frames[1]
    splits = frames[2] if use_fundamentals else None
    if close.empty:
        raise RuntimeError("段 1 の株価を取得できませんでした")
    base = base_date_of(close.reindex(columns=tickers))
    if base is None:
        raise RuntimeError("段 1 の基準日を決められませんでした (終値がそろっていません)")
    base_date = base.date().isoformat()
    if await screening_repo.run_exists(STAGE, version_tag, base_date):
        return {"skipped": True, "base_date": base_date}
    close, volume = close.loc[:base], volume.loc[:base]
    fundamentals = None
    if use_fundamentals:
        filings = await fundamentals_repo.load_filings(tickers)
        fundamentals = fundamental_factors(
            filings, close.reindex(columns=tickers), splits.loc[:base] if splits is not None else None, base
        )
        covered = float(fundamentals["earnings_yield"].notna().mean()) if len(fundamentals) else 0.0
        if covered < MIN_FUNDAMENTAL_COVERAGE:
            # 決算の数字のない銘柄は値動きの因子だけの平均になり、点数が極端に出やすい
            logger.warning("screen stage1 v2: 決算の数字があるのはユニバースの %.0f%% だけです", covered * 100)
    scores = build_scores(close, volume, members, config.settings.screen_stage1_top, fundamentals)
    run_id = await screening_repo.save_run(
        stage=STAGE,
        version=version_tag,
        base_date=base_date,
        universe_version=version,
        n_universe=len(members),
        scores=scores,
    )
    n_scored = sum(1 for s in scores if s["score"] is not None)
    if n_scored < len(members) * 0.9:
        logger.warning("screen stage1: only %d of %d tickers were scored", n_scored, len(members))
    return {
        "run_id": run_id,
        "version": version_tag,
        "base_date": base_date,
        "universe": len(members),
        "scored": n_scored,
        "selected": sum(1 for s in scores if s["selected"]),
        "coverage": float(np.round(n_scored / max(len(members), 1), 3)),
    }
