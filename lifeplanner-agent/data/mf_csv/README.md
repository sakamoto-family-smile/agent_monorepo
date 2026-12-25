# MF CSV 配置ディレクトリ

Money Forward ME からエクスポートした **実家計データ CSV** をここに置く。

## 取り扱いルール

- **実データは一切コミットしない**。`.gitignore` により `*.csv` は自動的に追跡対象外になっている
- **追跡対象**は本 README と `.gitkeep` のみ
- 共有・アップロードする場合は事前に匿名化すること

## 置き方

```
data/mf_csv/
├── README.md            (本ファイル・tracked)
├── .gitkeep             (tracked)
└── 収入・支出詳細_2026-04-01_2026-04-30.csv  (ignored)
```

## エンコーディング

Shift-JIS（CP932）が既定。UTF-8 で保存し直したものも取り込み側で判定する。

## 取り込み

ここは手元に CSV を置いておくだけの場所で、置いても取り込まれない。取り込み方は 3 つ（詳しくは [`../../README.md`](../../README.md) の §0.11）:

- LINE のトークに CSV を送る
- Mac mini の `data/local/inbox/` に置く
- `curl -X POST http://127.0.0.1:8004/api/upload -H "X-Household-ID: family" -F "file=@<CSV>"`

**ファイル名は変えない。** 名前の期間（`_2026-04-01_2026-04-30`）を見て、ME で消した明細を取り消している。
