"""yfinance から多数の銘柄の日足 (調整後の終値と出来高。始値も選べる) をまとめて取る。

ここだけは外部に触れる。yfinance は使う側 (stock-analysis-agent・llm-eval) が依存に持つので、
このパッケージでは extras (``stock-factors[fetch]``) にとどめ、関数の中で import する。
取得元の負荷とレート制限に配慮し、``batch_size`` 銘柄ずつ ``pause`` 秒あけて取る。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from datetime import date, timedelta

import pandas as pd

log = logging.getLogger(__name__)

BATCH_SIZE = 100
PAUSE_SEC = 1.0
RETRIES = 2

# 指定すると yfinance に配当・分割の列も求める (``actions=True``)
ACTION_FIELDS = ("Dividends", "Stock Splits")

Downloader = Callable[..., pd.DataFrame]


def _yf_download(**kwargs) -> pd.DataFrame:
    import yfinance as yf

    return yf.download(**kwargs)


def _field(raw: pd.DataFrame, name: str, tickers: Sequence[str]) -> pd.DataFrame:
    if isinstance(raw.columns, pd.MultiIndex):
        if name not in raw.columns.get_level_values(0):
            return pd.DataFrame(index=raw.index)
        return raw[name]
    # 1 銘柄だけのときに平らな列で返る版がある
    return raw[[name]].set_axis([tickers[0]], axis=1) if name in raw.columns else pd.DataFrame()


def download_bars(
    tickers: Sequence[str],
    start: date,
    end: date,
    *,
    fields: Sequence[str] = ("Close", "Volume"),
    auto_adjust: bool = True,
    batch_size: int = BATCH_SIZE,
    pause: float = PAUSE_SEC,
    retries: int = RETRIES,
    download: Downloader | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[pd.DataFrame, ...]:
    """``start``〜``end`` (両端を含む) の値を ``fields`` の順に返す (既定は調整後の終値と出来高)。

    ``auto_adjust=False`` なら終値は分割だけを調整した値になる (時価総額の計算に使う)。
    ``fields`` に ``"Stock Splits"`` を入れると、分割の倍率 (分割のない日は 0) も返す。
    index は日付 (昇順)、列は銘柄。列は ``"Close"`` (なければ最初の項目) にそろえる。

    取れなかった銘柄は列がない (または全て NaN)。
    """
    download = download or _yf_download
    fields = tuple(fields)
    key = "Close" if "Close" in fields else fields[0]
    parts: list[tuple[pd.DataFrame, ...]] = []
    tickers = list(dict.fromkeys(tickers))
    empty = tuple(pd.DataFrame() for _ in fields)

    def fetch(batch: list[str]) -> tuple[pd.DataFrame, ...] | None:
        """取れた分を返す。例外が続いて諦めたら None。"""
        for attempt in range(retries + 1):
            try:
                raw = download(
                    tickers=batch,
                    start=start.isoformat(),
                    end=(end + timedelta(days=1)).isoformat(),
                    auto_adjust=auto_adjust,
                    actions=any(f in ACTION_FIELDS for f in fields),
                    group_by="column",
                    threads=True,
                    progress=False,
                )
            except Exception as exc:  # noqa: BLE001 - yfinance は失敗の型が一定しない
                log.warning(
                    "download failed (%d/%d) for %d tickers: %s",
                    attempt + 1,
                    retries + 1,
                    len(batch),
                    exc,
                )
                sleep(pause * 5 * (attempt + 1))
                continue
            if raw is None or raw.empty:
                return empty
            return tuple(_field(raw, name, batch) for name in fields)
        return None

    k = fields.index(key)
    for i in range(0, len(tickers), batch_size):
        batch = tickers[i : i + batch_size]
        got_batch = fetch(batch)
        if got_batch is None:
            if i + batch_size < len(tickers):
                sleep(pause)
            continue
        frames = list(got_batch)
        # yfinance はレート制限や一時的な失敗でも例外を出さず、その銘柄を空で返す。
        # 間をあけて 1 度だけ取り直す (上場廃止などで取れない銘柄は、取り直しても空のまま)
        main = frames[k]
        missing = [t for t in batch if t not in main.columns or main[t].isna().all()]
        if missing:
            sleep(pause * 5)
            again = fetch(missing) or empty
            got = [t for t in missing if t in again[k].columns and again[k][t].notna().any()]
            if got:
                frames = [
                    pd.concat([f.drop(columns=got, errors="ignore"), a.reindex(columns=got)], axis=1)
                    for f, a in zip(frames, again, strict=True)
                ]
        if not frames[k].empty:
            parts.append(tuple(frames))
        if i + batch_size < len(tickers):
            sleep(pause)
    if not parts:
        return empty
    out = [pd.concat([p[j] for p in parts], axis=1).sort_index() for j in range(len(fields))]
    for frame in out:
        frame.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
    out = [f.loc[:, ~f.columns.duplicated()] for f in out]
    columns = out[k].columns
    return tuple(f.reindex(columns=columns) for f in out)
