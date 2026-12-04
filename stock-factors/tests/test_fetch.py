from datetime import date

import numpy as np
import pandas as pd

from stock_factors.fetch import download_bars


def _fake(calls):
    def download(tickers, start, end, **kwargs):
        calls.append(list(tickers))
        idx = pd.DatetimeIndex(["2026-11-26", "2026-11-27"])
        cols = pd.MultiIndex.from_product([["Close", "Volume"], tickers])
        data = np.arange(len(idx) * len(cols), dtype=float).reshape(len(idx), len(cols))
        return pd.DataFrame(data, index=idx, columns=cols)

    return download


def test_downloads_in_batches_and_joins_columns():
    calls: list[list[str]] = []
    slept: list[float] = []
    close, volume = download_bars(
        ["A", "B", "C"],
        date(2026, 11, 26),
        date(2026, 11, 27),
        batch_size=2,
        download=_fake(calls),
        sleep=slept.append,
    )
    assert calls == [["A", "B"], ["C"]]
    assert list(close.columns) == ["A", "B", "C"] and list(volume.columns) == ["A", "B", "C"]
    assert len(close) == 2 and slept == [1.0]


def test_retries_then_gives_up_quietly():
    attempts = []

    def failing(**kwargs):
        attempts.append(1)
        raise RuntimeError("rate limited")

    close, volume = download_bars(
        ["A"], date(2026, 1, 1), date(2026, 1, 2), download=failing, sleep=lambda s: None
    )
    assert len(attempts) == 3 and close.empty and volume.empty


def test_refetches_tickers_that_came_back_empty_once():
    calls: list[list[str]] = []

    def download(tickers, start, end, **kwargs):
        calls.append(list(tickers))
        idx = pd.DatetimeIndex(["2026-11-27"])
        cols = pd.MultiIndex.from_product([["Close", "Volume"], tickers])
        df = pd.DataFrame(1.0, index=idx, columns=cols)
        if len(calls) == 1:  # 最初は B がレート制限で空
            df[("Close", "B")] = np.nan
        return df

    close, volume = download_bars(
        ["A", "B"], date(2026, 11, 27), date(2026, 11, 27), download=download, sleep=lambda s: None
    )
    assert calls == [["A", "B"], ["B"]]
    assert close.notna().all().all() and set(close.columns) == {"A", "B"}
    assert list(volume.columns) == list(close.columns)


def test_fields_selects_open_and_close():
    def download(tickers, start, end, **kwargs):
        idx = pd.DatetimeIndex(["2026-11-26", "2026-11-27"])
        cols = pd.MultiIndex.from_product([["Open", "Close", "Volume"], tickers])
        df = pd.DataFrame(2.0, index=idx, columns=cols)
        df.loc[:, ("Open", slice(None))] = 1.0
        return df

    opened, close = download_bars(
        ["A", "B"],
        date(2026, 11, 26),
        date(2026, 11, 27),
        fields=("Open", "Close"),
        download=download,
        sleep=lambda s: None,
    )
    assert (opened == 1.0).all().all() and (close == 2.0).all().all()
    assert list(opened.columns) == ["A", "B"] and list(close.columns) == ["A", "B"]


def test_split_field_asks_for_actions_and_unadjusted_close():
    seen = {}

    def download(tickers, start, end, **kwargs):
        seen.update(kwargs)
        idx = pd.DatetimeIndex(["2026-11-26", "2026-11-27"])
        cols = pd.MultiIndex.from_product([["Close", "Stock Splits"], tickers])
        df = pd.DataFrame(0.0, index=idx, columns=cols)
        df.loc[:, ("Close", slice(None))] = 100.0
        df.loc[pd.Timestamp("2026-11-27"), ("Stock Splits", "A")] = 2.0
        return df

    close, splits = download_bars(
        ["A"],
        date(2026, 11, 26),
        date(2026, 11, 27),
        fields=("Close", "Stock Splits"),
        auto_adjust=False,
        download=download,
        sleep=lambda s: None,
    )
    assert seen["actions"] is True and seen["auto_adjust"] is False
    assert splits["A"].tolist() == [0.0, 2.0]
    assert (close["A"] == 100.0).all()


def test_default_does_not_ask_for_actions():
    seen = {}

    def download(tickers, start, end, **kwargs):
        seen.update(kwargs)
        return _fake([])(tickers, start, end)

    download_bars(["A"], date(2026, 11, 26), date(2026, 11, 27), download=download, sleep=lambda s: None)
    assert seen["actions"] is False and seen["auto_adjust"] is True
