# stock-factors

日本株の多段の絞り込みの段 1 (値動きの因子と点数) を、外部に触れない純粋な関数として持つパッケージ (PROPOSAL-0020)。

- stock-analysis-agent: 毎日の点数 (`app/agents/screening/`)
- llm-eval: 過去の検証 (`llm-eval backtest-screen`)

の両方が path dep で使い、同じ計算になるようにする。

## 設計原典

[`../docs/PROPOSALS/0020-stock-multistage-screening.md`](../docs/PROPOSALS/0020-stock-multistage-screening.md)

## 主要 API

```python
from stock_factors import (
    compute_factors, read_jpx_list, score_factors, select_by_trading_value, select_top,
)

as_of, listings = read_jpx_list(xlsx_bytes)            # JPX の上場銘柄一覧 (内国株式のみ)
value = select_by_trading_value(close, volume, n=1000)  # 20 営業日の平均売買代金の上位
factors = compute_factors(close, volume)                # 最終行の日付の因子 (高いほど良い向き)
scored = score_factors(factors, sectors)                # 業種の中の順位を等しい重みで平均
top = select_top(scored["score"], sectors, n=100, per_sector=15)
```

`close` / `volume` は index が日付 (昇順)、列が銘柄の DataFrame。最終行の日付を基準日とみなす。

外部に触れるのは `stock_factors.fetch.download_bars` (yfinance から 100 銘柄ずつ、間をあけて取る) だけで、
yfinance は extras `stock-factors[fetch]` にしている。

## テスト

```bash
uv sync --dev
uv run pytest
uv run ruff check stock_factors tests
```
