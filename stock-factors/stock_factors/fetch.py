"""yfinance から多数の銘柄の日足 (調整後の終値と出来高) をまとめて取る。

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
    batch_size: int = BATCH_SIZE,
    pause: float = PAUSE_SEC,
    retries: int = RETRIES,
    download: Downloader | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``start``〜``end`` (両端を含む) の調整後の終値と出来高。index は日付 (昇順)、列は銘柄。

    取れなかった銘柄は列がない (または全て NaN)。
    """
    download = download or _yf_download
    closes: list[pd.DataFrame] = []
    volumes: list[pd.DataFrame] = []
    tickers = list(dict.fromkeys(tickers))

    def fetch(batch: list[str]) -> tuple[pd.DataFrame, pd.DataFrame] | None:
        """取れた分を返す。例外が続いて諦めたら None。"""
        for attempt in range(retries + 1):
            try:
                raw = download(
                    tickers=batch,
                    start=start.isoformat(),
                    end=(end + timedelta(days=1)).isoformat(),
                    auto_adjust=True,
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
                return pd.DataFrame(), pd.DataFrame()
            return _field(raw, "Close", batch), _field(raw, "Volume", batch)
        return None

    for i in range(0, len(tickers), batch_size):
        batch = tickers[i : i + batch_size]
        got_batch = fetch(batch)
        if got_batch is None:
            if i + batch_size < len(tickers):
                sleep(pause)
            continue
        close, volume = got_batch
        # yfinance はレート制限や一時的な失敗でも例外を出さず、その銘柄を空で返す。
        # 間をあけて 1 度だけ取り直す (上場廃止などで取れない銘柄は、取り直しても空のまま)
        missing = [t for t in batch if t not in close.columns or close[t].isna().all()]
        if missing:
            sleep(pause * 5)
            c2, v2 = fetch(missing) or (pd.DataFrame(), pd.DataFrame())
            got = [t for t in missing if t in c2.columns and c2[t].notna().any()]
            if got:
                close = pd.concat([close.drop(columns=got, errors="ignore"), c2[got]], axis=1)
                volume = pd.concat(
                    [volume.drop(columns=got, errors="ignore"), v2.reindex(columns=got)], axis=1
                )
        if not close.empty:
            closes.append(close)
            volumes.append(volume)
        if i + batch_size < len(tickers):
            sleep(pause)
    if not closes:
        return pd.DataFrame(), pd.DataFrame()
    close = pd.concat(closes, axis=1).sort_index()
    volume = pd.concat(volumes, axis=1).sort_index()
    for frame in (close, volume):
        frame.index = pd.to_datetime(frame.index).tz_localize(None).normalize()
    close = close.loc[:, ~close.columns.duplicated()]
    volume = volume.loc[:, ~volume.columns.duplicated()]
    return close, volume.reindex(columns=close.columns)
