# llm-gateway

エージェントの LLM 呼び出しを集める gateway 一式 (設計: [PROPOSAL-0014](../docs/PROPOSALS/0014-llm-gateway.md))。
LiteLLM Proxy と Langfuse をローカルの docker compose で動かす (GCP 版は PROPOSAL-0014 の PR4)。

| 部品 | 中身 | 公開先 |
|---|---|---|
| `litellm` | LiteLLM Proxy v1.108.3 (ダイジェスト固定)。別名 `stock-analysis` / `stock-analysis-next` / `stock-eval-light` (評価の補助の軽いモデル) / `stock-screen` / `roster-ocr` / `fujisawa-embedding` / `fujisawa-answer` / `household-analyst` (Vertex AI) / `household-analyst-claude` / `household-receipt` | `127.0.0.1:4000` と、エージェント用のネットワーク `llm-gateway-agents` (`http://litellm:4000`) |
| `litellm-db` | gateway 用の Postgres (バーチャルキー・予算・利用額) | compose 内のみ |
| `llm-eval` | 評価サービス ([PROPOSAL-0018](../docs/PROPOSALS/0018-stock-report-eval-drift.md))。`eval/` | compose 内と `llm-gateway-agents` (外には出さない) |
| Langfuse | 公式 compose (`langfuse/upstream-docker-compose.yml`, v4.76.0) + `langfuse/override.yml` | 画面 `127.0.0.1:3000` |

## 起動

```bash
cp config/gateway.env.example config/gateway.env    # 値を入れる
cp config/langfuse.env.example config/langfuse.env  # 値を入れる
make up
make health
```

## バーチャルキーの発行

エージェントごとにキーを分け、使える別名・30 日あたりの上限 (API 料金換算の USD)・1 分あたりの回数を付ける。
キーは `ENV_FILE` の `LLM_GATEWAY_KEY` に書き込まれ、画面には出ない。

```bash
make key ALIAS=stock-analysis-agent ENV_FILE=../stock-analysis-agent/config/local.env
# 上限を変える: python3 scripts/issue_key.py stock-analysis-agent --budget 50 --rpm 20 --env-file ...
```

定額プランの間も、上限は LiteLLM が API 料金換算で数えるので、超えると呼び出しが断られる。

固定パネル・再実行・外れの要因調べ (PROPOSAL-0018 §4.5) は、利用者の分析と予算を分けた別のキーで呼ぶ。
`PANEL_LLM_GATEWAY_KEY` に書き込まれる (別名は `stock-analysis` / `stock-analysis-next` / `stock-eval-light`、30 日 100 USD、10 回/分)。

```bash
make panel-key ENV_FILE=../stock-analysis-agent/config/local.env
```

多段の絞り込みの段 2 (PROPOSAL-0020 PR4) は、さらに別のキーで軽いモデル (`stock-screen`) だけを呼ぶ。
`SCREEN_LLM_GATEWAY_KEY` に書き込まれる (30 日 20 USD、20 回/分。週 120 件ほど)。

```bash
make screen-key ENV_FILE=../stock-analysis-agent/config/local.env
```

couple-roster-bot の写真の読み取り ([PROPOSAL-0021](../docs/PROPOSALS/0021-couple-roster-bot.md) PR5) は、別名 `roster-ocr` だけを呼ぶキーを使う。
`LLM_GATEWAY_KEY` に書き込まれる (30 日 5 USD、5 回/分)。写真と読み取った名前・住所は Langfuse に残さない (次の節)。

```bash
make roster-key ENV_FILE=../couple-roster-bot/config/local.env
```

lifeplanner-agent の家計の質問とレシートの読み取り ([PROPOSAL-0022](../docs/PROPOSALS/0022-household-finance-analyst.md)) は、別名 `household-analyst` (Gemini)・`household-analyst-claude`・`household-receipt` (定額プランの Claude) だけを呼ぶキーを使う。
`LLM_GATEWAY_KEY` に書き込まれる (30 日 5 USD、20 回/分)。質問・家計の明細・レシートの写真は Langfuse に残さない (次の節)。

```bash
make household-key ENV_FILE=../lifeplanner-agent/config/local.env
make household-key ENV_FILE=../lifeplanner-agent/config/local.env UPDATE=1    # 発行済みのキーに、足した別名を許す
```

## 本文を Langfuse に残さない

個人の情報を送る呼び出し (`roster-ocr` / `household-analyst` / `household-analyst-claude` / `household-receipt`) は、次の 2 つを **両方** そろえて本文を残さないようにする。

1. 呼び出しのたびに `x-litellm-enable-message-redaction: true` を送る (1 本目の span の入出力を伏せる)
2. litellm の環境変数 `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT` (`docker-compose.yml` に設定済み)。
   これが無いと、2 本目の span `raw_gen_ai_request` に質問・答えがそのまま載る

- 利用量・費用・時間は残る。ヘッダを付けない呼び出しの入出力も、今までどおり残る
- `x-litellm-disable-callbacks` は LiteLLM の有償版だけの機能で、無償版では黙って無視される。これには頼らない
- **エラーのときは残ることがある**: 送った履歴の形が壊れているときなど、LiteLLM の例外文に本文の一部が入り、Langfuse とコンテナのログに載る。
  呼ぶ側は、道具の呼び出し 1 つごとに結果を 1 つ返した形の正しい履歴だけを送り、道具の定義に個人の情報を書かない
- LiteLLM を上げたら、架空の本文で呼び、Langfuse に残らないことを確かめ直す

## Vertex AI

Vertex AI は gateway からだけ呼ぶ。アプリは GCP の認証情報を持たず、バーチャルキーで別名を呼ぶ。
Vertex の認証は litellm コンテナにだけ置く、Vertex 専用のサービスアカウント `sa-llm-gateway-vertex` の鍵を使う。

| 別名 | 向き先 | 使う側 |
|---|---|---|
| `fujisawa-embedding` | `vertex_ai/gemini-embedding-001` (768 次元、task_type なし) | fujisawa-platform の ETL、fujisawa-info-bot の検索 |
| `fujisawa-answer` | `vertex_ai/gemini-3.5-flash` (思考は最小) | fujisawa-info-bot の回答と、検索対象かどうかの判定 |
| `household-analyst` | `vertex_ai/gemini-3.5-flash` (思考は低) | lifeplanner-agent の家計の質問 (`ANALYST_BACKEND=gemini` のとき) |

- `fujisawa-embedding` は pgvector に入っているベクトルと同じモデル・同じ呼び方 (task_type を付けない) にしてある。替えると全件の埋め込み直しが要る
- `fujisawa-answer` を替えるときは `litellm/config.yaml` の `model` を替える (アプリは別名のまま)。`reasoning_effort` は Gemini 用なので、Claude にするなら外す。
  定額プランの `anthropic/...` には向けられない (トークンを送るのは Claude Code の CLI で、fujisawa-info-bot はバーチャルキーだけで呼ぶ)
- 鍵は `config/vertex/vertex-sa.json` (git 管理外、600) に置き、litellm に読み取り専用で渡す。鍵が無くても gateway は起動し、Vertex の別名の呼び出しだけが失敗する

### 権限を絞る

鍵が漏れたときにできることを、Vertex のモデルを呼ぶことだけにする。

- **カスタムロール** `llmGatewayVertexPredict` (`aiplatform.endpoints.predict` だけ)。`generateContent` も埋め込みの `predict` もこれで足りる。
  `roles/aiplatform.user` はモデル・データセット・エンドポイントの作成や削除まで含むので使わない
- **SA はこの用途専用**。ほかのサービス (Cloud Run の SA など) と共有しない。鍵を使った呼び出しは Cloud Audit Logs に SA 名で残る
- **鍵の期限**: 個人のプロジェクトで組織が無く、`iam.serviceAccountKeyExpiryHours` を組織ポリシーで強制できない。
  代わりに 90 日ごとに `make vertex-rotate` で入れ替える (`make vertex-status` は 90 日を超えた鍵があると失敗する)
- **使いすぎ**: バーチャルキーの予算 (`make fujisawa-key`、30 日 20 USD) に加え、GCP の予算アラートを設定しておく
- Workload Identity 連携 (WIF) は、GCP が信頼する ID の発行元 (AWS・Azure・OIDC の IdP など) が Mac mini に無いので使っていない。
  X.509 証明書の WIF にしても秘密鍵を Mac mini に置くことは変わらない

### 鍵の用意・入れ替え

`config/gateway.env` に `VERTEX_PROJECT` と `VERTEX_LOCATION` (既定 `asia-northeast1`) を書いてから実行する
(`VERTEX_CREDENTIALS` は compose が鍵の場所に固定している)。gcloud はプロジェクトのオーナーでログインしておく。

```bash
make vertex-sa       # 初回: ロール・SA・付与を作り、鍵を置いて litellm を作り直す (何度実行してもよい)
make vertex-rotate   # 90 日ごと: 新しい鍵 → litellm を作り直す → 古い鍵を消す
make vertex-status   # 鍵の ID と作成日 (鍵の中身は出さない)
make fujisawa-key ENV_FILE=../fujisawa-info-bot/config/local.env
make fujisawa-etl-key ENV_FILE=../fujisawa-info-bot/config/etl.env   # 埋め込みだけ・予算を分けたキー
curl -sS http://127.0.0.1:4000/v1/embeddings -H "Authorization: Bearer <バーチャルキー>" \
  -H 'content-type: application/json' -d '{"model":"fujisawa-embedding","input":["藤沢市"]}' | head -c 200
```

## エージェント側の設定 (Agent SDK / Claude Code)

stock-analysis-agent は `LLM_GATEWAY_URL` / `LLM_GATEWAY_KEY` / `LLM_GATEWAY_MODEL` / `LLM_MODEL` を設定すると、
下の環境変数と `modelOverrides` を自分で組み立てる (`app/agents/llm_options.py`)。
ローカル本番の compose は `llm-gateway-agents` ネットワークに入るので、先にここで `make up` しておく。

| 環境変数 | 値 |
|---|---|
| `ANTHROPIC_BASE_URL` | gateway の URL |
| `ANTHROPIC_CUSTOM_HEADERS` | `x-litellm-api-key: Bearer <バーチャルキー>` と、分析ごとの `x-litellm-trace-id: <32 桁の 16 進>` を改行で並べる |
| `CLAUDE_CODE_OAUTH_TOKEN` | 定額プランのトークン (Vertex AI に移るまで)。gateway がそのまま Anthropic に渡す |
| `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY` | 設定しない (定額プランのトークンの代わりに送られる) |

Claude Code の設定 `modelOverrides` で別名を既知のモデルに対応付ける (例: `{"claude-opus-5-5": "stock-analysis"}`)。
対応付けがないと CLI は別名を未知のモデルとして扱い、毎回 1 本目の呼び出しが 400 で失敗してから送り直す。

## Langfuse v4 の注意

- v4 は OpenTelemetry でしかトレースを受けない。LiteLLM の callback は `langfuse_otel` を使う。
- `x-litellm-trace-id` は Langfuse の **session ID** になる (トレースは呼び出しごと)。分析 1 回 = 1 セッションとして扱う。
- 従来のトレース・スコア読み出し API は使えない。スコアの書き込み (`POST /api/public/scores`、`sessionId` 指定可)、データセット、Annotation Queue、`/api/public/v2/observations`、`/api/public/v2/metrics` は使える。

### ClickHouse のメモリと診断ログ

- 上限は 6GB (`langfuse/override.yml`)。足りなくなると Langfuse の画面や API が 422 を返し、記録が欠ける。
  `docker logs --since 1h llm-gateway-langfuse-worker-1 2>&1 | grep -ci "memory limit"` が 0 でなければ疑う。
- ClickHouse 自身の診断ログ (`system.trace_log` など) は止めてある (`langfuse/clickhouse/system-logs.xml`)。
  `query_log` は Langfuse が読むので 30 日、`error_log` は 7 日残す。
- 設定を変えても、すでにあるログのテーブルは消えない。保存期間を変えたテーブルは、古い方が `query_log_0` のような名前で残る。

## 評価サービス (llm-eval)

stock-analysis-agent のレポートを 21 営業日後に実績と突き合わせて採点し、スコアを Langfuse の分析のセッションに付ける
(設計: [PROPOSAL-0018](../docs/PROPOSALS/0018-stock-report-eval-drift.md))。

- **取り込み (毎時)**: エージェントの内部 API (`GET /internal/reports`、`http://stock-analysis-agent:8080`) から新しいレポートを読む。本文は保存せず、判断・予測帯・版などの数値だけを `data/eval/llm-eval.db` に残す
- **採点 (毎日 `EVAL_SCORE_TIME` JST)**: 予測帯の最終日の引け後に、yfinance の調整後の終値で採点する。
  方向 (TOPIX 比・絶対・個別部分)、予測帯の的中 (80%・50%)、PIT、ブライアー、CRPS の近似、外乱のタグ (相場・業種・決算・マクロ・為替・コーポレートアクション)
- **Langfuse**: `direction_topix` / `direction_abs` / `band_hit_80` / `band_hit_50` / `brier` / `crps` / `disturbance` / `miss_cause`。id は (レポート, 名前) から決めるので、送り直しても重複しない
- **取り込みのたびの検査**: 株価の基準日の古さ、最後の行の判断、免責文、本文の数値と保存した値の食い違い。問題があればまとめて LINE。モデル・プロンプトの版が変わったら記録する
- **毎日の検査 (採点の後)**: EDINET・ニュース検索の取得失敗の割合 (直近 7 日で 20% 超)、取り込み・採点が 3 日以上成功していないこと
- **週次まとめ (`EVAL_WEEKLY_WEEKDAY` / `EVAL_WEEKLY_TIME`、既定は土曜 12:00)**: 直近 8 週の精度 (95% 信頼区間つき)、判断・確信度の割合の変化 (カイ二乗、同じ期間の TOPIX を併記)、
  ツールの呼び出し回数・長さ・費用・処理時間の分布の変化 (PSI > 0.25 かつ入れ替え検定で p < 0.01)、外れの要因、版の変化を LINE で送る。
  予測帯を外れた分析と検査で問題のあった分析は Langfuse の Annotation Queue (`EVAL_ANNOTATION_QUEUE`) に入れる。評価の項目 `review_cause` も最初に作る
- **再実行の一致率 (週次)**: エージェントは固定パネルのうち 5 銘柄の入力を四半期ごとに保存し、毎週その入力のまま分析し直す (`run_kind=replay`)。
  同じ入力の前回と判断が変わった割合を直近 4 週で見て、40% を超えたら週次まとめで知らせる。再実行は採点しない
- **外れの要因のニュースでの調べ (`EVAL_NEWS_CAUSE_ENABLED`、既定は無効)**: 採点の後、予測帯を外れて要因が「不明」な分析を、
  エージェントの `POST /internal/news-cause` に頼んで期間中のニュースから 1 行で調べる (gateway の `stock-eval-light` と Brave Search はエージェント側)。
  見つかれば要因を「個別ニュース」にし、週次まとめに 1 行で出す。`llm-eval news-causes` で 1 回だけ流せる
- **LINE**: LINE のトークンはエージェントにだけ置く。llm-eval は内部 API (`POST /internal/notify`) に文面を渡し、エージェントが `HEALTH_NOTIFY_USER_IDS` に送る
- **多段の絞り込みの採点 ([PROPOSAL-0020](../docs/PROPOSALS/0020-stock-multistage-screening.md)、`EVAL_SCREEN_ENABLED`、既定は無効)**: エージェントが毎日保存する段 1 の点数 (約 1000 銘柄) を `GET /internal/screens` から取り込み、
  週の最後の営業日の回だけを 21 営業日後に採点する (点数と TOPIX 比の超過リターンの順位相関 = IC、上位 10% と下位 10% の差、上位 100 の超過)。
  集計の信頼区間は、期間の重なり (約 4 回分) を見込んだ Newey–West で出す
- **段 1 の過去の検証 (`backtest-screen`)**: 今の JPX の一覧の全銘柄の日足を yfinance から 100 銘柄ずつ取って `screen_bars` に保存し (次からは取り直さない)、
  毎月末に段 1 を計算して翌 21 営業日と突き合わせる。今上場している銘柄だけを使うので、成績はよく出すぎる (生き残りの偏り)。
  `--version s1-v2` は決算の因子を足した版 (PR3)。エージェントから取り込んだ決算の数字 (`fundamentals`、提出日の翌日から使う) と、
  分割だけを調整した終値 (`screen_split_bars`、時価総額に使う) で計算する。`--fundamentals-only` で決算の数字のある銘柄だけに絞る
- **仮想売買 ([PROPOSAL-0019](../docs/PROPOSALS/0019-stock-paper-trading-sim.md)、`EVAL_SIM_ENABLED`、既定は無効)**: 採点の後、パネル・利用者の分析の判断に従って売買したとして
  全戦略 (`long_only` / `long_short` / 基準の `equal` / `topix`、定義は `llm_eval/resources/sim_strategies.json`) を最初から計算し直し、`sim_trades` / `sim_nav` / `sim_stats` に置き換える。
  約定は分析の後の最初の東証の始値、決済は採点と同じ 21 営業日後の終値、片道 0.10%・貸株料 年 1.15%・1 株単位。
  損益・TOPIX 比・最大下落・IR (4 週ブロックのブートストラップの信頼区間)・組ごとの IC・判断を入れ替えた 1,000 通りとの比較 (p 値) を出す。
  戦略は登録した日より後の分析だけを数え、定義を変えて版を上げ忘れると止まる。統計的な検証で、発注はしない

```bash
cp config/eval.env.example config/eval.env
make eval-token ENV_FILE=../stock-analysis-agent/config/local.env   # 内部 API のトークンを両方に書く
make up                                                              # llm-eval も起動する。エージェントも再起動する
make eval-summary                                                    # 採点済みの件数と的中率 (95% 信頼区間つき)
docker compose --env-file config/gateway.env --env-file config/langfuse.env run --rm -e EVAL_NOTIFY_ENABLED=false llm-eval weekly  # 週次まとめを送らずに表示する
docker compose --env-file config/gateway.env --env-file config/langfuse.env run --rm llm-eval calibrate-k  # k を決め直す
docker compose --env-file config/gateway.env --env-file config/langfuse.env run --rm llm-eval screen-summary  # 段ごとの週の IC などのまとめ (段 2・3 は前の段への上乗せも)
docker compose --env-file config/gateway.env --env-file config/langfuse.env run --rm llm-eval backtest-screen --years 10 --out /data/backtest-screen.json  # 初回は日足の取得に 10〜20 分
docker compose --env-file config/gateway.env --env-file config/langfuse.env run --rm llm-eval backtest-screen --version s1-v2 --fundamentals-only --years 5  # 決算の因子を足した版
docker compose --env-file config/gateway.env --env-file config/langfuse.env run --rm llm-eval sim --since 2026-09-01  # 登録前の分析も含めた参考の計算 (保存しない)
docker compose --env-file config/gateway.env --env-file config/langfuse.env run --rm llm-eval funnel-summary  # 段ごとの上乗せ (常に有効な区間と、負けていないか)
```

テスト: `cd eval && uv sync --dev && uv run pytest`。worktree で build するときは `LLM_EVAL_TAG` で別のタグにする。
共有の因子のパッケージ `../stock-factors` を使うので、compose を使わずに build するときは `docker build --build-context factors=../stock-factors -t llm-eval:local eval` とする。
