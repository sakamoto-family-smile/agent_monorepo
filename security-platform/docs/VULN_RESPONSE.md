# 脆弱性対応フレームワーク (ローカル優先)

外部の脆弱性情報を取り込み (A1)、社内資産と照合し (A2)、依存ライブラリの改修を
PR まで自動で進める (B) ためのフレームワーク。まずはローカルで常駐させ、
情報を運用 DB (SQLite) に集約し、分析用に DuckDB へ蓄積する。

| 段階 | 範囲 | 状態 |
|---|---|---|
| L0 | `data/` レイアウト、SQLite 3 ファイル + Alembic、イベント (outbox + JSONL)、dbt 雛形、`services.yaml`、docker compose | ✅ |
| L1 | A1: OSV 全エコシステム (全量 + 差分)、CISA KEV、FIRST EPSS、名寄せ、変化検知、ブートストラップ。分析: 鮮度・リードタイム・エコシステム別・KEV カバレッジ | ✅ |
| L2 | A2: lockfile・本番イメージ (OS パッケージ・ランタイム本体・同梱ライブラリ) の照合と優先度、例外 (誤検知・リスク受容)。通知: P1 の即時通知・日次まとめ (LINE)、GitHub Issues (private リポジトリ)、取得停止のアラート | ✅ |
| L3 | B: 依存の決定的更新、差分検査、PR 作成・自動マージ・マージ後の追跡 | 🚧 PyPI (uv.lock) まで。npm・P1 の悪性パッケージの除去・LLM による修正案は次の段階 |
| L4 | A1 の非構造ソース: IPA・JPCERT 注意喚起、ベンダー告知、セキュリティニュース、VulnerableMCP。LLM で根拠付き抽出し、一次情報が見つからないものは `unconfirmed` として照合に使わない | 🚧 フィードの取得・LLM での抽出・確度の判定と照合・早期警告まで (PR1〜PR3) |

## アーキテクチャ

実線が実装済み、点線が今後の段階。

```mermaid
flowchart LR
  subgraph EXT["外部情報源"]
    OSV["OSV.dev<br/>GHSA・PYSEC・Debian ほか全エコシステム"]
    KEV["CISA KEV"]
    EPSS["FIRST EPSS"]
    NEWS["注意喚起・公式の告知・調査会社<br/>(L4: RSS / Atom)"]
  end

  subgraph HOST["ローカル (docker compose)"]
    subgraph INTEL["intel サービス — A1"]
      COL["Collector<br/>osv / kev / epss / reports"] --> NRM["正規化・CVE で名寄せ"]
      NRM --> CHG["変化検知"]
    end
    EXR["extractor サービス (L4)<br/>Claude Code で記事から抽出<br/>DB なし・夜だけ"]
    LLMQ[("data/llm/<br/>in・out")]

    RAW[("data/raw/<br/>生データ (不変)")]
    IDB[("data/intel.db<br/>Advisory・KEV・EPSS<br/>履歴・events")]
    OSVDB[("data/osv-db/<br/>osv-scanner 用")]
    COL -- "記事の依頼" --> LLMQ
    LLMQ <--> EXR
    LLMQ -- "結果 (原文と突き合わせ)" --> COL

    subgraph DET["detection サービス — A2 (L2)"]
      SBOM["SBOM<br/>lockfile + 本番イメージ"] --> MAT["照合<br/>intel.db の契約ビュー"]
      MAT --> TRI["優先度・Triage"]
    end
    DDB[("data/detection.db<br/>Finding・events")]

    subgraph REM["remediation サービス — B (L3)"]
      MIR["origin/main の写し<br/>10 分ごと"]
      WK["計画<br/>上げるパッケージと版"]
      GUARD["差分検査"] --> PRC["PR・自動マージ<br/>マージ後の追跡"]
    end
    subgraph UPD["remediation-updater (隔離。トークン・DB なし)"]
      UVL["uv lock --upgrade-package"]
    end
    EGR["remediation-egress<br/>PyPI だけ中継"]
    RDB[("data/remediation.db")]
    MAIN[("data/remediation/main<br/>origin/main の写し")]

    subgraph NTF["notify サービス (LINE・Issues に送るのはここだけ)"]
      NEV["P1 の即時通知"]
      NHL["取得停止の監視"]
      NDG["日次まとめ"]
      NIS["Issues の同期"]
    end
    NDB[("data/notify.db<br/>カーソル・送信記録・監視状態")]

    subgraph AN["analytics サービス"]
      DBT["dbt-duckdb<br/>security_build_*.duckdb → 差し替え"]
    end
    DUCK[("data/security.duckdb<br/>staging / marts / history")]
    EVJ[("data/events/*.jsonl<br/>イベントの保管")]
  end

  REPO["GitHub の main<br/>lockfile・config/services.yaml"]
  IMGSBOM[("data/sbom/images/<br/>動いているイメージの SBOM<br/>launchd で 1 時間ごと (ホスト)")]
  HOSTINV[("data/sbom/hosts/<br/>開発 PC のツール一覧<br/>launchd で 1 日 1 回 (ホスト)")]
  NOTIFY["LINE (専用 Bot)<br/>GitHub Issues (private)"]
  PR["GitHub PR<br/>(CI が通れば自動マージ。P1 は人)"]
  UI["DuckDB UI<br/>make duck-ui"]

  OSV --> COL
  KEV --> COL
  EPSS --> COL
  COL --> RAW
  COL --> OSVDB
  CHG --> IDB
  IDB --> EVJ
  NEWS --> COL

  REPO -- "tarball" --> MIR
  MIR --> MAIN
  MIR -- "job_runs" --> RDB
  MAIN --> SBOM
  RDB -- "写しの更新" --> NHL
  IDB -- "v_advisories・v_report_claims (読み取り専用)" --> MAT
  IDB -. "advisory.changed" .-> MAT
  TRI --> DDB
  IMGSBOM --> SBOM
  HOSTINV --> SBOM
  DDB -- "finding.* (読み取り専用)" --> NEV
  IDB -- "source_runs" --> NHL
  DDB --> NDG
  DDB --> NIS
  NEV & NHL & NDG & NIS --> NOTIFY
  NEV & NHL & NDG & NIS --> NDB
  DDB -- "findings (読み取り専用)" --> WK
  MAIN --> WK
  WK -- "jobs/in" --> UVL
  UVL -- "jobs/out" --> GUARD
  UVL --> EGR
  IDB -- "v_advisory_affected" --> GUARD
  PRC --> PR
  PRC --> RDB
  RDB -- "remediation.* (読み取り専用)" --> NEV

  IDB -- "ATTACH (読み取り専用)" --> DBT
  DDB -.-> DBT
  RDB -.-> DBT
  DBT --> DUCK
  DUCK --> UI

```

境界の決まりは 3 つ。

- 運用 DB 1 ファイルにつき書き込むサービスは 1 つ。他のサービスの DB は `mode=ro` で開く
- サービス間はイベントでつなぐ。発行側 DB の `events` を受信側がカーソル付きで読む (GCP では Pub/Sub に置き換える)
- 分析は運用 DB を読み取り専用で ATTACH するだけで、運用側に書き戻さない

### 毎時の差分取り込み (intel)

途中で落ちても取りこぼさないよう、トランザクションの区切りを次のようにしている。

```mermaid
flowchart TD
  A["modified_id.csv を新しい順に読む<br/>カーソルの 2 時間前まで"] --> B{"同じ modified で<br/>取り込み済み?"}
  B -- yes --> SKIP["取得しない"]
  B -- no --> C{"1 エコシステムで<br/>3,000 件超?"}
  C -- yes --> Z["そのエコシステムの all.zip を取得"]
  C -- no --> D["レコードを個別取得"]
  Z --> RAW["data/raw/ に保存 (読み取り専用)"]
  D --> RAW
  RAW --> T1["トランザクション 1 (1,000 件ごと)<br/>osv_records 書き込み<br/>+ advisories_dirty に積む"]
  T1 --> T2["トランザクション 2 (1,000 件ごと)<br/>dirty を再集計 → 変化検知<br/>→ advisory_history + events → dirty から消す"]
  T2 --> J["commit 後に events を JSONL へ追記"]
  J --> CUR["カーソルを進める"]
  T1 -. "ここで落ちても" .-> NEXT["次の実行の最初に dirty を回収"]
  NEXT -.-> T2
```

## 使い方

Docker Compose v2.24 以降が必要。コンテナはホストの UID で動く (`make up` が `HOST_UID` / `HOST_GID` を渡す)。

```bash
cd security-platform
make up                           # mkdir -p data && docker compose up -d --build。初回はブートストラップから
docker compose logs -f intel      # = make logs-vuln
make duck-ui                      # ホストで DuckDB UI を開く (http://localhost:4213)
```

単発で動かす場合 (どれも `docker compose run` でコンテナ内から実行する):

```bash
make vuln-migrate        # data/{intel,detection,remediation}.db を作成
make intel-bootstrap     # 初回全量 (中断しても続きから再開)
make intel-osv           # OSV 差分 / intel-osv-full / intel-kev / intel-epss
make intel-reports       # L4: config/feeds.yaml のフィードの記事を取り込む (常駐の intel も 1 時間ごとに実行)
make intel-extract       # L4: extractor の結果を取り込み、確度を判定し、新しい記事の抽出を依頼する (常駐の intel も 1 時間ごと)
make intel-claims        # L4: 記事から抜き出した主張と確度の一覧 (ARGS="--all" で根拠のないものも)
make llm-check           # L4: config/llm.env のトークンで LLM を呼べるか確かめる
make llm-run LIMIT=3     # L4: 抽出待ちの記事を今すぐ処理する (常駐の extractor は夜 3 時から 3 時間だけ動く)
make llm-eval            # L4: 評価用の記事で抜き出しの精度を見る
make intel-health        # 情報源ごとの最終成功時刻 (古いものがあれば exit 1。DB には書かない)
make detection-scan      # lockfile・本番イメージを照合して findings を更新 (常駐の detection も 1 時間ごとに実行)
make detection-findings  # 未対応の Finding を優先度・期限順に表示
make detection-running   # 動いているコンテナのイメージの SBOM を作る (ホストで実行。1 時間ごとに自動。下記)
make detection-images    # Cloud Run のイメージの SBOM を作る (ホストで実行。再開したときだけ。下記)
make detection-host      # 開発 PC のツール一覧を作る (ホストで実行。定期実行は make host-inventory-install)
make host-check          # Mac とコンテナの状態を集める (ホストで実行。定期実行は make hostcheck-install)
make detection-exceptions ARGS="list"   # 例外の一覧 (add / revoke は下記)
make notify-test         # LINE にテスト送信
make notify-digest       # 日次まとめを今すぐ送る (その日にまだ送っていなければ)
make notify-health       # 取得停止の監視項目の今の状態
make remediation-status  # B: origin/main の写しと自動改修の状態 (改修ごとの PR・状態・止まった理由)
make remediation-retry ARGS="--service <id>"  # B: 失敗した版の記録を消して、次の計画でやり直させる
make analytics           # dbt build → data/security.duckdb を差し替え
```

SQLite に書くのはコンテナの中からだけにする。ホストの macOS から `uv run` で書くと、
Docker Desktop の VM をまたいで同じ WAL ファイルを共有することになり、壊れる恐れがある。
同じ VM の中では `data/.locks/<name>.lock` (flock) で書き込みを 1 プロセスに絞っており、
常駐中の intel のジョブと手動実行が重なると、後から来た方が `WriterBusy` ですぐ失敗する。

コンテナに渡す設定は `config/vuln.env` だけ (雛形 `config/vuln.env.example`)。
`config/.env` の API キーなどはコンテナに渡さない。主な設定:

| 変数 | 既定 | 内容 |
|---|---|---|
| `OSV_ECOSYSTEMS` | (全部) | 対象エコシステム (CSV)。全量取得・差分取得の両方に効く |
| `HEALTHCHECK_PING_BASE` | (なし) | 例 `https://hc-ping.com/<ping-key>`。ジョブの成否を `sec-<job>` に ping する |
| `RAW_RETENTION_DAYS` | 30 | KEV・EPSS・OSV 差分の生データ保持日数 |
| `OSV_RAW_FULL_SNAPSHOTS_KEPT` | 2 | OSV 全量の保持世代数 (完了した実行だけを数える) |
| `MIN_FREE_DISK_GB` | 10 | 空きがこれを下回ったら全量のダウンロードを止める |
| `IMAGE_SBOM_MAX_AGE_DAYS` | 7 | Cloud Run のイメージの SBOM がこれより古いと照合時に警告する |
| `HOST_HISTORY_DAYS` | 90 | 開発 PC で過去に入っていた版を、悪性パッケージとだけ照合し続ける日数 |
| `HOSTCHECK_MAX_AGE_HOURS` | 3 | Mac の状態の収集がこれより古いと、`make host-health` が止まっているとみなす |
| `HOST_SNAPSHOT_RETENTION_DAYS` | 30 | Mac の状態のファイルを残す日数 |
| `HOST_INVENTORY_MAX_AGE_HOURS` | 48 | 開発 PC のツール一覧がこれより古いと、収集が止まっているとして通知する |

`make detection-images` はホストで動くので、環境変数か `config/.env` の `GCP_PROJECT`
(空なら gcloud の既定のプロジェクト) と `SYFT_IMAGE` (既定はダイジェスト固定の syft) を読む。
`make detection-host` も同じく `config/.env` の `HOST_ID` (空ならホスト名) と
`HOST_INVENTORY_ROOTS` (`.mcp.json` を探す場所。既定 `~/development`) を読む。

## 運用 (ローカル常駐)

- **止まったことに気づく**: Mac のスリープ・Docker Desktop の停止・再起動後の未ログインで取得は止まる。
  `HEALTHCHECK_PING_BASE` を設定し、監視側 (Healthchecks.io など) で ping が途絶えたら通知させる。
  あわせて「スリープしない」設定と Docker Desktop の自動起動を有効にしておく
- **失敗時の再試行**: ジョブが失敗すると 5 分 → 10 分 → 20 分 … と倍々に待つ (上限 6 時間、
  かつ実行間隔まで)。全量取得が途中で失敗したら、その実行で落としたファイルはすぐ消す
- **データ量の目安** (2026-10 時点の実測): OSV 全量 約 3.2GB (45 エコシステム)、
  `modified_id.csv` 約 150MB、変更は 1 日 1 万件前後 (多い日は 18 万件)、KEV 約 2MB、EPSS 1 日 約 3MB。
  KEV は内容が変わったときだけ、EPSS は `score_date` が変わったときだけ生データを保存する
- **404 のレコード**: `modified_id.csv` に載っているのに本文が 404 のものは `osv_missing` に記録し、
  次の差分取得から最大 24 回取り直す。`make intel-health` に件数が出る。OSV 側での削除の検出は未対応
- **バックアップ**: 生データと osv-scanner DB は取り直せるが、次は作り直せない。
  `data/intel.db` の `advisory_history` / `events` / `source_runs`、`data/security.duckdb` の
  `history.*`、`data/events/`。これらを毎日、暗号化して外部に退避する
  (SQLite は `sqlite3 data/intel.db ".backup ..."` をコンテナ内で実行する)
- **イベントの受信側**: `seq` は DB ファイルの中でだけ意味を持つ。受信側はカーソルと一緒に
  発行側の `db_info.epoch` を持ち、DB が作り直されたら 0 から読み直す。payload には `schema_version` が入る
- **時刻**: DB には UTC で保存する。dbt のセッションも UTC に固定している (スナップショットの時刻がずれないように)

## データの持ち方

| 層 | 場所 | 書き込み元 | 役割 |
|---|---|---|---|
| 生データ | `data/raw/<source>/dt=YYYY-MM-DD/` | intel | 取得したものを改変せず保存 (書き込み後は読み取り専用)。OSV 全量は新しい 2 世代を保持。フィードは `reports/` |
| 運用 DB | `data/intel.db` | intel のみ | Advisory・KEV・EPSS・変化履歴・取得記録・イベント・フィードの記事 (`reports`・`feeds`)・抽出 (`report_extractions`・`report_claims`)・記事から作った Advisory (`claim_advisories`) |
| 抽出の受け渡し | `data/llm/in/` `data/llm/out/` `data/llm/state/` | in は intel、out・state は extractor | 記事 1 件ごとの依頼と結果 (JSON)。intel が取り込んだら消す。state はその日の回数・止まった理由 |
| | `data/detection.db` | detection のみ | Finding・SBOM・例外・早期警告 (`early_warnings`)・照合の実行記録・イベント |
| | `data/notify.db` | notify のみ | イベントのカーソル・送った通知・監視項目の状態・Issue の対応 |
| | `data/remediation.db` | remediation のみ | ジョブの実行記録・改修 (`runs`・`run_steps`)・失敗した版 (`attempts`)・まとめ方 (`service_modes`)・イベント |
| 改修の受け渡し | `data/remediation/jobs/in/` `jobs/out/` | in は remediation、out は remediation-updater | 改修 1 回ごとの依頼 (対象のディレクトリの写しと上げる版) と結果 (更新後の uv.lock)。remediation が回収したら消す |
| main の写し | `data/remediation/main` → `snapshots/<sha>/` | remediation | origin/main のコミットの中身 (GitHub の tarball)。detection はこれを照合する。1 つ前の世代まで残す |
| SBOM | `data/sbom/images/<service_id>.json` + `blobs/sha256-<digest>.cdx.json` | ホスト (1 時間ごと)。Cloud Run の分は `make detection-images` | 動いているコンテナの一覧 (`_running.json`) と、イメージの SBOM (CycloneDX)。ダイジェストごとに 1 つ、参照されなくなったら消す |
| ツール一覧 | `data/sbom/hosts/<host_id>.json` | `make detection-host` (ホスト、launchd) | 開発 PC のツール一覧 (独自の JSON)。本人だけが読める権限 (0600) で書く。過去の版は detection.db の `host_components` |
| Mac の状態 | `data/host/snapshots/<時刻>.json` | `make host-check` (ホスト、launchd) | macOS の設定・常駐するもの・待ち受けポート・コンテナの動かし方・公開口。本人だけが読める権限 (0600) で書き、30 日で消す |
| イベント | 各 DB の `events` + `data/events/type=*/dt=*/<producer>.jsonl` | 発行側 | 受信側は発行側 DB を読み取り専用で開き、自分の `event_cursors` で位置を持つ |
| 分析 DB | `data/security.duckdb` | analytics | dbt で組み立てる。スキーマ `staging` / `marts` / `history` |
| osv-scanner DB | `data/osv-db/osv-scanner/<ecosystem>/all.zip` | intel | osv-scanner でのオフライン照合用。OSV 全量取得のたびに更新 (A2 は intel.db の契約ビューで照合するので使っていない) |

DuckDB を運用 DB にしないのは、同時に書き込めるのが 1 プロセスだけで、書き込み中は他から
開けないため。dbt は `security_build_<ランダム>.duckdb` に作ってから `security.duckdb` に置き換えるので、
UI で開いたままでも更新は止まらない (開き直すと新しい内容が見える)。
intel のブートストラップが終わるまでは dbt snapshot (とその下流) を実行しない。
取り込み途中の状態を「変化」として履歴に残さないため。

## A1 の取り込み

| 情報源 | ジョブ | 間隔 | 方法 |
|---|---|---|---|
| OSV (GHSA・PYSEC・各ディストリビューション等を含む) | `osv` | 1 時間 | ルートの `modified_id.csv` (新しい順) をカーソルまで読み、変更レコードを個別取得。1 エコシステムで 3,000 件を超えたらそのエコシステムは `all.zip` で取り直す |
| | `osv_full` | 7 日 | 全エコシステムの `all.zip` を再取得 (取りこぼしの回収と osv-scanner DB の更新) |
| CISA KEV | `kev` | 1 時間 | 全件 JSON |
| FIRST EPSS | `epss` | 1 日 | 全件 CSV.gz |
| 注意喚起・公式の告知・調査会社 (L4) | `reports` | 1 時間 | `config/feeds.yaml` の RSS / Atom を条件付き GET。下記 |

ブートストラップ (初回) はエコシステム単位で進捗を記録するので、中断しても続きから再開する。
差分カーソルの起点は最初に開始した時点の値に固定するので、再開までの間の更新も取りこぼさない。
差分取得はカーソルの 2 時間前から読み (エクスポートの遅れ対策)、同じ `modified` で取り込み済みのものは取得しない。
レコードの書き込みと同じトランザクションで「再集計待ち (`advisories_dirty`)」を積むので、
再集計の途中で落ちても次の実行で回収される。形式の壊れたレコードは飛ばして `source_runs.skipped` に数える。
KEV のスナップショットが既存件数の半分未満なら壊れているとみなして反映しない。
ブートストラップ中は `advisory.changed` も履歴も書かず、取り込み結果を変化検知の基準値にする。
完了時に `advisory.bootstrap_completed` を 1 件だけ発行する。全エコシステムの全量は
数 GB のダウンロードと、マシンによって数十分〜1 時間程度の処理になる見込み
(PyPI 単体で約 2.7 万件 / 40 秒を確認)。

### フィードの記事 (L4)

`config/feeds.yaml` のフィード (公的機関・公式の告知・サプライチェーン調査会社) を 1 時間ごとに取得し、
記事を intel.db の `reports` に入れる。この段階では照合にも通知にも使わない
(LLM での抽出・確度の判定・照合は下記)。

- フィードは外部の信頼できない入力として扱う。XML は defusedxml で読み (DTD・外部実体を拒否)、1 フィード 5 MB で打ち切る。
  本文の HTML はタグを落としたテキストとリンク先の一覧 (`links_json`、一次情報の確認に使う) にする。スクリプトは捨てる
- ETag / Last-Modified で条件付き GET し、内容が変わったときだけ原文を `data/raw/reports/` に保存する
- 記事は `report_id` (フィードと guid から決まる) で 1 件にし、本文が変われば更新する。
  フィードを初めて取れたときに既にあった記事は `initial = 1` (古い記事で通知しないため)
- 1 つのフィードが失敗しても他は続ける (失敗は `feeds` に記録)。全部失敗したときだけジョブを失敗にする
- フィードの追加・削除は `config/feeds.yaml` を直して `make up` (イメージに焼き込む)。消したフィードは `enabled = 0` になり監視をやめる

### 記事からの抽出 (L4)

記事から「どのエコシステムのどのパッケージ (版) が悪性・侵害・脆弱か」を LLM で抜き出し、
原文と突き合わせてから intel.db の `report_claims` に入れる。確度の判定と照合・早期警告は次の節。

```mermaid
flowchart LR
  R[("reports")] -->|絞り込み| IN["data/llm/in/<br/>記事 1 件 = 1 ファイル"]
  IN -->|読み取り専用| X["extractor<br/>claude -p (道具なし)"]
  X --> OUT["data/llm/out/"]
  OUT -->|grounding| C[("report_claims")]
```

- **extractor は DB を持たない。** 記事は外部の信頼できない入力 (プロンプトインジェクションの恐れ) なので、
  extractor コンテナには記事 (`data/llm/in/`、読み取り専用) と `config/llm.env` だけを渡す。
  ルートファイルシステムは読み取り専用、権限 (capabilities) はすべて外す
- **Claude Code を道具なしで動かす。** `claude -p` に `--tools ""`・`--strict-mcp-config`・`--setting-sources ""`・
  `--no-session-persistence` を付け、出力は `--json-schema` で形を固定する (`src/llm/schema.py`)。
  子プロセスに渡す環境変数は `CLAUDE_CODE_OAUTH_TOKEN` と最低限のものだけ
  (`ANTHROPIC_API_KEY` があると `-p` ではそちらが優先されて従量課金になるため渡さない。`--bare` はトークンを読まないので使わない)
- **原文との突き合わせ (grounding)。** 根拠の 1 文 (`quote`) とパッケージ名が記事にそのまま含まれる主張だけを
  `grounded = 1` にする。記事にない版・CVE などは落として `notes_json` に書く。`grounded = 0` は評価のために残すだけ
- **対象の絞り込み。** 初回の取得で既にあった記事 (`initial = 1`)・脆弱性や悪性パッケージ・侵害の語を含まない記事は
  LLM にかけない (`skipped`)。本文が変わった記事は抽出し直す。2026 年 10 月の実績では 1 日 3〜4 件
- **重大ニュースの brief (PROPOSAL-0015)。** 同じ 1 回の呼び出しで、記事の重大度 (`critical`〜`none`)・
  日本語の要約 (140 字以内)・分類 (`topics`)・CVE / GHSA の ID も出させ、`report_extractions` に保存する
  (notify の重大ニュースに使う)。要約に改行・URL があるもの、知らない分類があるものは brief だけ捨てる (主張は取り込む)。
  報道 (`trust: news`) の記事は brief だけを使い、主張は照合・早期警告に使わない。報道の依頼は 1 日 (UTC) 30 件までで、
  公式・調査会社の記事を先に依頼する
- **Max プランの枠を使い切らない。** Max プランの上限は対話の利用と共有なので、常駐の extractor は夜
  (`LLM_RUN_HOUR` 時から `LLM_WINDOW_HOURS` 時間、既定 3〜6 時) だけ、1 日 `LLM_DAILY_LIMIT` 回 (既定 80) まで呼ぶ。
  認証の失敗・利用上限ではその夜は止め、記事は次の夜にやり直す。有料のプロバイダへは自動で切り替えない
- **失敗のやり直し。** 1 件ごとの失敗は 3 回までやり直し、それでも駄目なら `failed`。続けて 3 件失敗したら LLM 側の問題とみなしてその回を止める
- **差し替え。** `LLM_PROVIDER` (`claude-code` / `fake`、`anthropic`・`gemini` は L4 PR4) と `LLM_MODEL` で選ぶ。
  主張ごとに provider・model・`prompt_version` を記録する。指示や出力の形を変えたら `PROMPT_VERSION` を上げ、
  `make llm-eval` で前後を比べる (評価用の記事は `src/llm/eval_cases.json`。記事の中の指示に従わないかも見る。
  brief は重大度が期待の範囲に入るか・critical の見逃し (`critical_missed`)・要約が検証を通るかを数える)
- **Claude Code の版は固定。** extractor イメージは npm の platform パッケージの tarball を SHA-512 を確かめてから入れる
  (`infra/Dockerfile` の `CLAUDE_CODE_VERSION`・`CLAUDE_CODE_SHA512_*`)。更新するときは公開から 1 週間以上たった版にし、
  registry の `dist.integrity` (base64) を 16 進にした値で置き換える

設定 (`config/llm.env`、git・Docker イメージには入らない):

| 変数 | 既定 | 内容 |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | (空) | `claude setup-token` で発行する Max プランの長期トークン (1 年)。空なら抽出しない (`llm:extractor` で知らせる) |
| `LLM_PROVIDER` / `LLM_MODEL` | `claude-code` / `haiku` | 抽出に使う LLM |
| `LLM_DAILY_LIMIT` | 80 | 1 日に LLM を呼ぶ回数の上限 |
| `LLM_RUN_HOUR` / `LLM_WINDOW_HOURS` / `LLM_TIMEZONE` | 3 / 3 / `Asia/Tokyo` | 常駐の extractor が動く時間帯 |

### 確度と照合 (L4)

LLM は抜き出すだけで、確からしさは決まったルールで決める (`src/intel/claims.py`。extract ジョブで抽出のたびに判定し直す)。

| status | 条件 | 使い道 |
|---|---|---|
| `ungrounded` | 根拠の 1 文・パッケージ名が記事にない | 評価のために残すだけ |
| `superseded` | 記事の ID (CVE・GHSA・MAL) が intel.db にある。悪性・侵害なら、同じパッケージの悪性パッケージの登録 (侵害は記事の版を含むもの) が OSV にある | 照合は OSV に任せる (判定し直さない) |
| `confirmed` | 公式の告知 (`trust: official`) で根拠の 1 文にパッケージ名があるもの (記事の中の別のパッケージとの取り違えを避ける)、または ID 付きの調査会社の報告 | 照合する (下記) |
| `unconfirmed` | それ以外 | 照合しない。使っているパッケージと同じ名前なら早期警告 |

- **照合に使う Advisory。** `confirmed` の主張は (エコシステム, パッケージ, 悪性か脆弱か) ごとに 1 件の Advisory
  (`SPI-` + 16 桁) にまとめて `claim_advisories` に入れ、契約ビュー (`v_advisories`・`v_advisory_affected`) に載せる。
  A2 の照合と優先度はそのまま使う (悪性・侵害は `kind = malicious` なので P1)。
  悪性 (`malicious`) はパッケージの全版、侵害 (`compromised`)・脆弱 (`vulnerable`) は記事にある版だけを照合する。
  版は記事の書き方のまま抜き出し、`src/intel/claim_versions.py` が個別の版と OSV の range に直す
  (`earlier than X`・`< X`・`before X` は X で修正、`<= X`・`X and earlier` は X まで、`A - B` は A から B まで、
  `>= A, < B` など)。range の修正版は `fixed_json` に入れ、Finding の修正版になる。
  版の無い・解釈できない侵害・脆弱、照合できないエコシステム (`Docker`・`other`) は Advisory にしない (早期警告だけ)。
  Open VSX の拡張は OSV の表記 `VSCode:https://open-vsx.org` に直す
- **OSV に載ったら。** 後から OSV に載る (`superseded`) か、記事の主張が無くなったら Advisory を取り下げる (`withdrawn`)。
  Finding は次の照合で閉じ、OSV の Advisory の方で開き直す (P1 の通知がもう一度届く)
- **記事が更新されたら。** 抽出し直している間は前の本文から抜き出した主張を使い続ける (Finding を揺らさない)
- **一次情報のリンク先での確認 (R9 の c) は未対応。** 調査会社の ID の無い報告は、OSV に載るまで `unconfirmed` のまま

#### 早期警告 (未確認情報)

detection が照合のたびに、Advisory にしていない主張 (`unconfirmed`、版の無い `confirmed` など) と、
使っている部品 (lockfile・本番イメージ・開発 PC、開発 PC の過去 90 日の版) をエコシステムと名前の完全一致で突き合わせる
(`src/detection/early_warning.py`。版は見ず、通知に「記事の版と一致するか」を添える)。

- 新しく当たったら detection.db の `early_warnings` に入れて `warning.opened` を出し、notify が「【未確認情報】」として LINE で送る
- Finding ではないので、優先度・期限・Issue の対象にしない。確認が取れて Advisory になる・OSV に載る・部品を外すと閉じる (知らせない)
- 名前は PyPI は PEP 503 で、拡張の ID と GitHub Actions は大文字小文字を区別せずに比べる。npm は区別する
- 記事にエコシステムが書かれず `other` になった主張 (axios・LiteLLM など) は、どのエコシステムの部品とも
  名前 (大文字小文字と `-` `_` `.` 空白の違いを無視) で突き合わせ、通知に「エコシステムの記載なし (名前だけ一致)」と添える

Max プランのトークンは本人の脆弱性監視のためだけに使う (Anthropic の規約では、他の人のリクエストを
自分のプランの認証情報で処理することは認められていない)。

### 名寄せ (Advisory)

OSV レコードを CVE 番号で 1 件の Advisory にまとめる (`src/intel/grouping.py`)。

- CVE がちょうど 1 つ → その CVE 番号が `advisory_id` (GHSA・PYSEC・DEBIAN-CVE などが合流)
- CVE が 2 つ以上 (USN・DSA などのまとめ告知) → 連鎖的な合流を避けるため自分の ID で独立
- CVE なし → エイリアス先の既存レコードに合流、無ければ自分の ID

深刻度は自分のレコードの最大 CVSS、無ければ深刻度ラベル (AlmaLinux 等は summary 先頭の
`Important:` 等から補う) で決める。どちらも無いときは `upstream` に挙がった Advisory 自身の深刻度の
最大を引き継ぐ (Chainguard・Wolfi の CVE なしレコード、USN・DSA などのまとめ告知)。引き継ぎは 1 段だけで、
upstream 側の深刻度が変わったら引き継いでいる Advisory も再集計する。`cvss_score` は自分のものだけを持つ。
最大値で決めるので、内容に関係なく高い点を付ける情報源 (`src/intel/rollup.py` の `FALLBACK_SOURCES`) は、
他の情報源に評価が無いときだけ使う。

KEV・EPSS は Advisory 行に持たず、`v_advisories` ビューで含む CVE から都度引く。
KEV にだけ載っている CVE (主に製品の脆弱性) は、パッケージ情報の無い Advisory として作る。

### 変化の種類 (`advisory.changed` の `change_types`)

`created` / `removed` (別 Advisory に合流) / `withdrawn` / `reinstated` /
`fixed_version_published` / `affected_changed` / `severity_changed` / `aliases_changed` /
`kev_added` / `kev_removed` / `epss_increased` (0.1 以上の上昇)。
1 回の実行で同じ Advisory に複数の変化があっても 1 イベントにまとめる。

## A2 の照合 (lockfile・本番イメージ・開発 PC)

`detection` サービスが 1 時間ごとに `config/services.yaml` の全サービスを照合する (`src/detection/`)。
`services.yaml` は照合のたびに読み直すので、main の変更は写しが更新された次の照合から効く (再起動は要らない)。
照合するモノレポは手元の作業コピーではなく、remediation が 10 分ごとに更新する origin/main の写し
(`data/remediation/main`) にする。手元がブランチや古い main のままでも照合が main (= 本番) とずれず、
自動改修の PR がマージされれば次の照合で Finding が閉じる。コンテナは外部と通信しない (`network_mode: none`)。
手元の変更を試しに照合したいときは `REPO_DIR` / `SERVICES_PATH` を上書きして `make detection-scan` する。

1. lockfile (`uv.lock` / `package-lock.json` v2 以降) と本番イメージの SBOM からコンポーネントを作る。
   lockfile では本番で読み込まれるもの (`runtime`) と、開発用の依存からしか届かないもの (`dev`) を分ける。
   同じパッケージが両方にあれば 1 つにまとめる (本番イメージに入っていれば `runtime`)
2. intel.db の契約ビューで照合する。範囲 (ECOSYSTEM / SEMVER) はバージョン順にイベントを評価し、
   範囲を持たない項目 (悪性パッケージ等) は列挙バージョンで照合する。取り下げ済みは照合しない
3. 優先度と期限を付けて findings と突き合わせる (新規 `open`・変化 `updated`・該当しなくなったら `resolved`)。
   lockfile を読めなかったサービスの Finding は閉じない

| 優先度 | 条件 | 期限 |
|---|---|---|
| P1 | 悪性パッケージ、または KEV 掲載 | 1 日 |
| P2 | Critical、または EPSS 10% 以上 | 7 日 |
| P3 | High | 30 日 |
| P4 | それ以外 | なし |

P1 以外は、dev 依存のみ、外部に公開していないサービス (`exposure: none`)、開発 PC のツールのどれかなら 1 段下げる (重ねては下げない)。
OS パッケージ (Debian) で修正版がまだ無いものは、P1 以外は P4 (期限なし) にする
(こちらで打てる手が無いため。修正版が出れば本来の優先度に戻り、そこから期限を数える)。
優先度が上がったら期限を今から数え直して早め、下がったら初回検知から数え直す。
変化は detection.db の `finding.opened` / `finding.reopened` / `finding.updated` / `finding.resolved` に出る。
分析 DB では `marts.mart_open_findings` / `marts.mart_findings_by_service` で見る。

### 動いているイメージの照合

Mac mini で動いている全コンテナのイメージを照合する。対象は `docker ps` から決めるので、登録し忘れたコンテナも漏れない。
detection コンテナは Docker に触れないので、SBOM の生成だけはホストで行う (`make hostcheck-install` で登録した 1 時間ごとの処理)。

```bash
make detection-running   # 今すぐ作る (docker が動くこと)。照合は次の scan
```

1. 動いているコンテナごとに、compose の `<プロジェクト>/<サービス>` とイメージのダイジェストを調べる (env・引数は読まない)
2. まだ SBOM の無いイメージだけ `docker save` で書き出し、通信できない syft コンテナ (`SYFT_IMAGE`、ダイジェスト固定) で CycloneDX にする
3. `data/sbom/images/_running.json` を書き換える。止まったコンテナは 24 時間だけ残す (作り直しの間に Finding を閉じないため)

どのサービスのものかは `services.yaml` の `containers` で決める。

| 場合 | 扱い |
|---|---|
| `containers` に当てはまる | そのサービスの Finding にする |
| どこにも当てはまらない | `container-<プロジェクト>` として照合し、「未登録」を LINE に知らせる |
| 決まった時間だけ動く | `local_images` にイメージのタグを書く。動いていないときも調べる |
| イメージを調べられない | 「調べられない」を LINE に知らせ、そのサービスの Finding は閉じない |

`docker compose build` でタグを付け替えた後、コンテナを作り直していないと、動いているイメージが手元から消えて調べられなくなる。
作り直せば (`docker compose up -d`) 直る。

### Cloud Run のイメージの照合

止めているあいだは使わない。再開 (コールドスタンバイ) したら、`services.yaml` の `images` に
Cloud Run のサービス (`cloud_run`) かジョブ (`cloud_run_job`) を書き、`exposure`・`deployed` も戻す。

```bash
make detection-images   # = uv run python -m src.detection images (gcloud にログイン済み・docker が動くこと)
```

1. `gcloud run services|jobs describe` で今のイメージを調べ、Artifact Registry でダイジェストに解決する
2. まだ SBOM の無いダイジェストだけ syft で CycloneDX にする。
   レジストリの認証は `gcloud auth print-access-token` の短命なトークンを環境変数で渡す
3. `data/sbom/images/<service_id>.json` を書き換える。1 つでも調べられなかったサービスは前回のまま残す

権限は Cloud Run の閲覧 (`run.services.get` / `run.jobs.get`) と Artifact Registry の読み取りがあればよい。
デプロイのたびに実行する。SBOM が `IMAGE_SBOM_MAX_AGE_DAYS` (既定 7 日) より古いと照合時に警告し、
`images` に書いたのに SBOM が無いサービスは照合が欠けているものとして Finding を閉じない。

### イメージの中身ごとの照合のしかた

| 中身 | エコシステム | 照合のしかた |
|---|---|---|
| OS パッケージ (`pkg:deb/debian`) | `Debian:<メジャー版>` | ソースパッケージ名 (purl の `upstream`) と Debian のバージョン (dpkg の比較規則) |
| OS パッケージ (`pkg:deb/ubuntu`) | `Ubuntu:<版>` | 同上 |
| OS パッケージ (`pkg:apk`) | `Alpine:<版>`・`Wolfi`・`Chainguard` | 元のパッケージ名 (purl の `upstream`) と apk の比較規則 |
| OS パッケージ (`pkg:rpm/redhat`) | `Red Hat:<メジャー版>` | パッケージ名と rpm の比較規則。修正版が出たものだけ (未修正のものは OSV に無い)。モジュールは同じ系列の更新とだけ比べる |
| 実行ファイルに埋め込まれたライブラリ (`pkg:golang`・`pkg:cargo`) | `Go`・`crates.io` | 名前と SemVer。Go は本体 (`stdlib`) も照合する |
| 実行環境・DB の本体 (`/usr/local` の python・node・redis・postgresql、NodeSource・PGDG の apt) | `Bitnami` | 上流のバージョン番号 (Bitnami の Advisory は上流の版で範囲を持つ) |
| 同梱ライブラリ (`pkg:pypi` / `pkg:npm`) | `PyPI` / `npm` | lockfile と同じ。ベースイメージの pip など lockfile に無いものも拾う |

その他の種類は SBOM には残すが、照合は未対応 (件数だけ数える)。

### Mac とコンテナの状態の収集 (PROPOSAL-0023)

Mac 本体の設定とコンテナの動かし方を 1 時間ごとに集める。今は集めるだけで、良し悪しの判定と通知は後の PR で足す。

```bash
make host-check                              # 1 回集めて data/host/snapshots/ に置く
make host-check ARGS='--only macos.firewall' # 項目を絞って表示する (保存しない)
make hostcheck-install                       # launchd に登録する (毎時 10 分とログイン時)
make host-health                             # 直近 24 時間に止まっていないか、確認できない項目が無いか
```

| 項目 | 内容 |
|---|---|
| `macos.*` | 版・FileVault・SIP・Gatekeeper・ファイアウォール・自動更新・画面ロック・自動ログイン・共有・XProtect・電源 |
| `persistence.*` | LaunchAgents / Daemons・読み込み済みのジョブ (Apple 以外)・cron・構成プロファイル・管理者・sudoers の一覧 |
| `network.listening` | 待ち受けている TCP ポートと公開範囲 |
| `docker.*` | 動いているコンテナのユーザー・権限・ポート・マウント・healthcheck |
| `tailscale.*` | Mac 本体とサイドカーの公開口。サイドカーは origin/main の設定ファイルと同じかも調べる |

- 各項目は、値が取れた `ok` か、理由つきの `unknown` のどちらかになる。`unknown` は「問題なし」ではない。
- 管理者権限は使わない。そのため sudoers は中身ではなく更新日時とサイズを見る。構成プロファイルはユーザーのものと MDM の有無だけ、
  ログイン項目は起動した常駐プログラムだけが分かる (一覧の取得は管理者の許可を求めて止まる)。UDP は調べない。
- コンテナの env・起動の引数、常駐するものの引数は残さない (認証情報が入りうるため)。

### 開発 PC の照合

開発 PC に入れたツール (エディタ拡張・MCP サーバー・Claude Code など) も照合する。
乗っ取られた拡張や改ざんされたパッケージは、入れた時点で PC の認証情報 (gh・gcloud・API キー) が狙われるため。
detection コンテナにホームディレクトリは見せず、一覧はホストで作る。

```bash
make detection-host            # = uv run python -m src.detection host (1 回だけ作る)
make host-inventory-install    # launchd に登録して毎日 8:30 に作る (スリープ中の回は復帰時、ログイン時にも 1 回)
make host-inventory-uninstall
```

| 集めるもの | 読む場所 | エコシステム |
|---|---|---|
| Claude Code (ネイティブ版) | `~/.local/bin/claude` のリンク先の版 | `npm` (`@anthropic-ai/claude-code` と同じ版番号) |
| VS Code の拡張 | `~/.vscode/extensions/*/package.json` | `VSCode` (Marketplace) |
| Cursor・Windsurf・VSCodium・Kiro などの拡張 | `~/.<editor>/extensions/*/package.json` | `VSCode:https://open-vsx.org` |
| npm のグローバル・npx のキャッシュ | `npm root -g`・`~/.npm/_npx/*/node_modules` (依存も含む) | `npm` |
| uv tool・uvx・pipx | 各環境の `*.dist-info/METADATA` (依存も含む) | `PyPI` |
| MCP サーバー | `~/.claude.json`・Claude Desktop・Cursor の設定と `HOST_INVENTORY_ROOTS` の下の `.mcp.json` | 版を 1 つに固定した `npx`・`uvx` の起動パッケージ |
| Homebrew | `brew info --json=v2 --installed` | 一覧に残すだけ (OSV に無いので照合しない) |

- 読むのはマニフェストと設定ファイルだけで、拡張やパッケージのコードは実行しない。
  MCP の設定は起動コマンドとパッケージ名だけを読み、env やそれ以外の引数 (トークン・接続文字列) は残さない
- 1 台を 1 つのサービス `host-<host_id>` として照合する。ホスト名は git に入れない (`services.yaml` には書かない)
- 悪性パッケージ (MAL) の登録は数日遅れることがあるので、更新などで消えた版も
  `HOST_HISTORY_DAYS` (90 日) のあいだは悪性パッケージとだけ照合する。当たれば P1 で、見つかった元は「開発 PC (過去に入っていた版)」。
  更新しても入れた時点の被害は消えないので、認証情報の取り替えなどを済ませたら例外 (`risk_accepted`) で閉じる
- 版を固定していない MCP サーバー (`npx -y pkg`・`@latest`) は、起動のたびに最新版を取りに行く。
  設定からは版が分からないので、npx のキャッシュに入った実物で照合する (一覧の `mcp_servers` に固定の有無を残す)
- 一覧が `HOST_INVENTORY_MAX_AGE_HOURS` (48 時間) より古いと、notify が `host:<host_id>` の停止として通知する

### 例外 (誤検知・リスク受容)

影響しないと判断した Finding は例外にする。例外は **detection.db にだけ** 持ち、モノレポ (public) には置かない
(理由付きの一覧は「受け入れたリスクの一覧」になり、公開すると攻撃の手がかりになるため)。

```bash
make detection-exceptions ARGS='add --advisory CVE-2019-1010022 --package glibc --kind false_positive \
  --reason "上流が脆弱性と認めていない (disputed)"'                      # --service 省略で全サービス
make detection-exceptions ARGS='add --service piyolog-analytics --advisory CVE-2026-xxxx --kind risk_accepted \
  --reason "該当の機能を使っていない。次のベースイメージ更新で解消" --expires 2026-12-31'
make detection-exceptions ARGS='list'            # --all で期限切れ・取り消し済みも
make detection-exceptions ARGS='revoke exc_...'  # 取り消し (行は残る)
```

- `false_positive` (誤検知) は期限なしでもよい。`risk_accepted` (受け入れ) は期限が必須で最長 180 日
- パッケージは名前で指定する (版が上がっても外れない)。省略するとその Advisory の全パッケージ
- 次の照合で該当する Finding は `suppressed` になり、通知・Issue・期限の対象から外れる。
  期限切れ・取り消しで `open` に戻り (`finding.reopened`)、期限はそこから数える

## 通知 (notify)

通知 (LINE・Issues) を送るのは notify サービスだけ。送り先の認証情報 (`config/notify.env`) もこのコンテナにだけ渡す。
detection.db・intel.db は読み取り専用で開き、自分の notify.db にだけ書く。

| 種類 | タイミング | 送り先 | 内容 |
|---|---|---|---|
| P1 の即時通知 | 5 分ごとに `finding.*` を読む | LINE | P1 の新規・再発・P1 への引き上げ。導入時 (と detection.db の作り直し) より前のイベントは送らない |
| 早期警告 (L4) | 5 分ごとに `warning.opened` を読む | LINE | 未確認の記事の主張と、使っているパッケージの名前が一致したもの (「未確認情報」と明記)。送る時点で閉じていれば送らない |
| 取得停止のアラート | 30 分ごと | LINE | 状態が変わったときだけ (停止・復旧)。対象は下表 |
| 日次まとめ | 毎日 `NOTIFY_DIGEST_HOUR` 時 (既定 9 時) 以降の最初の確認 | LINE | 優先度別の件数、前回からの新規・解消・期限切れ、未確認情報 (早期警告) の一覧、記事からの情報 (前回から抜き出した主張の確度別の件数と、確認済み・未確認の一覧)、7 日以内に切れる例外、止まっているもの |
| 自動改修 (B) | 5 分ごとに `remediation.*` を読む | LINE | 止まった・P1 の修正 PR・マージ後も閉じない・デプロイの失敗・トークンの期限 (下の「B 自動改修」)。その他は日次まとめ |
| Issues | 30 分ごと | GitHub Issues | `NOTIFY_ISSUE_MIN_PRIORITY` (既定 P3) までの未対応を、パッケージごとに 1 Issue。内容が変われば更新、なくなればクローズ、再発で再オープン |

| 監視項目 | 止まっているとみなす条件 |
|---|---|
| `intel:<source>` | 最終成功が取得間隔の 3 倍より古い (osv・kev・reports・extract 3 時間、epss 3 日、osv_full 21 日) |
| `feed:<feed_id>` | そのフィードの最終成功が 24 時間より古い。一度も取れていなければ 3 回続けて失敗したとき |
| `llm:extractor` | 抽出待ちの記事が 48 時間より前から残っている (extractor が止まっている・トークンが空か期限切れ・利用上限)。直近の停止理由を添える |
| `detection:scan` | 照合の最終成功が照合間隔の 3 倍より古い (3 時間) |
| `containers:sbom` | 動いているコンテナの SBOM の収集が `HOSTCHECK_MAX_AGE_HOURS` (3 時間) より古い |
| `containers:unscanned` | イメージを調べられないコンテナがある |
| `containers:unregistered` | `services.yaml` に無いコンテナが動いている |
| `sbom:<service>` | Cloud Run のイメージの SBOM が `IMAGE_SBOM_MAX_AGE_DAYS` (7 日) より古い |
| `host:<host_id>` | 開発 PC のツール一覧が `HOST_INVENTORY_MAX_AGE_HOURS` (48 時間) より古い (launchd が止まっている・PC を使っていない) |
| `remediation:mirror` | origin/main の写し (照合の対象) の最終更新が更新間隔の 3 倍より古い (30 分) |
| `analytics:build` | 分析 DB (`data/security.duckdb`) の更新の最終成功が `ANALYTICS_INTERVAL_MINUTES` の 3 倍より古い (3 時間) |

送った通知は `notifications.dedupe_key` で記録し、LINE には `X-Line-Retry-Key` を付けるので、途中で落ちても二重に送らない。
送り先が未設定なら送らずに `skipped` として記録し、処理は進める。Issues は 1 回の同期で最大 40 件まで変更する (残りは次回)。

### 準備

1. **LINE**: LINE Developers で通知専用の Messaging API チャネルを作り、長期のチャネルアクセストークンを発行する。
   Bot を友だち追加し、自分の userId (チャネル基本設定の「あなたのユーザー ID」) を控える
2. **GitHub**: **private** リポジトリを作り (例: `gh repo create <owner>/security-findings --private`)、
   fine-grained personal access token をそのリポジトリだけ・Issues の Read and write で発行する。
   モノレポ (public) には立てない (未対応の脆弱性の一覧になるため)
3. `cp config/notify.env.example config/notify.env` に書き、`make up` → `make notify-test`

## B 自動改修 (依存の更新 PR)

`remediation` サービスが、修正版のある Finding から依存の更新 PR を作り、CI が通れば自動でマージさせる
(`src/remediation/`)。今は PyPI (`uv.lock`) だけ。

| ジョブ | 間隔 | 内容 |
|---|---|---|
| mirror | 10 分 | origin/main の写しを最新にする (detection が照合する対象) |
| plan | 60 分 | サービスごとに上げるパッケージを決め、updater に依頼する |
| collect | 5 分 | updater の結果を差分検査にかけ、通れば PR を作って自動マージを予約する |
| track | 10 分 | PR の CI・マージ・写しへの反映・照合での解消・自動デプロイの結果を追う。トークンの期限も見る |

**対象と上げる版**

- `services.yaml` で `auto_remediation: true` かつ lockfile に `uv.lock` があるサービス。自動改修から外すには false にする
- `open`・修正版あり・優先度が `REMEDIATION_MIN_PRIORITY` (既定 P3) まで・見つかった元がそのサービスの `uv.lock` の Finding
  (本番イメージだけにあるものは lockfile を直しても消えないので対象外)
- パッケージごとに、全 Advisory の修正版のうち最大の版まで上げる。その版を intel で照合し直し、修正版のある
  Advisory がまだ当たれば、当たらなくなる版まで引き上げる (範囲が複数ある Advisory のため)
- メジャーバージョンが上がるもの (0.x は 2 つ目の数字) は見送る (破壊的な変更を含みうるので、LLM による修正案か人に回す)
- 照合が写しより古く、写しの lockfile ではもう上がっているものは依頼しない (下げてしまわないように)

**1 サービス 1 本**: 同時に進める改修はサービスごとに 1 本 (同じ uv.lock を書き換える PR が並ぶと、
1 本マージした時点で残りがぶつかる)。まとめた PR の CI が落ちたら、そのサービスは次から 1 パッケージずつにする。
1 つだけでも落ちる・上げられない・差分検査で止まった (パッケージ, 版) は `attempts` に残し、同じ版では二度と試さない
(修正版が変われば試す。やり直させるときは `make remediation-retry`)。

**隔離** (uv lock はパッケージのビルドでそのパッケージのコードを動かしうるため):

| コンテナ | 持つもの | 通信 | すること |
|---|---|---|---|
| remediation | GitHub のトークン (`config/remediation.env`)、DB (detection・intel は読み取り専用) | GitHub | 計画・差分検査・PR の作成・追跡。パッケージのコードは動かさない |
| remediation-updater | 依頼 (`jobs/in`、読み取り専用) と結果 (`jobs/out`) だけ。トークン・DB・作業コピーは無い | remediation-egress 経由で PyPI だけ | `uv lock --upgrade-package <名前>==<版>`。全部まとめて上げられなければ 1 つずつ試し、上げられたものだけで作り直す |
| remediation-egress | 何も持たない | 外 | `CONNECT pypi.org:443` / `files.pythonhosted.org:443` だけを中継する (平文の HTTP・別のホストは 403) |

updater は外に出られない内部ネットワーク (`updater`) にだけつなぎ、ルートファイルシステムは読み取り専用、作業は tmpfs、
権限 (capabilities) は無し。依頼に入れるのは写しから取り出した対象のサービスと path 依存のディレクトリだけ。

**差分検査** (updater が返した uv.lock は信頼しない。1 つでも外れたら PR にしない):

1. lockfile の設定 (requires-python・resolution-markers など) が変わっていない (形式の版 `revision` が上がるのは許す)
2. 名前と版が同じパッケージは、中身 (取得元・ハッシュ・依存) も前と完全に同じ
3. 上げたパッケージは指定した版になっている
4. それ以外に変わったパッケージは 5 個まで、メジャーバージョンは上がらない
5. 新しい版の取得元は前と同じ PyPI のインデックス、ファイルは files.pythonhosted.org、sha256 のハッシュ付き
6. 新しい版を intel の Advisory で照合して、新しく当たるもの・悪性・修正版があるのに残るものが無い

**PR**: タイトルは `chore(<service>): 依存の更新`、本文は「依存の更新」だけ (どの脆弱性かは LINE と DB にだけ残す)。
コミットは GitHub の API で作り、変わるファイルが lockfile 1 つだけであることを確かめてから PR にする。
P1 (悪性・KEV) を含むものは自動マージせず、LINE で知らせて人がマージする。

**マージの後**: 写しがマージを含んだら (`landed`) 次の照合を待ち、対象の Finding が lockfile の側で閉じたら `verified`。
閉じなければ `not_resolved` として知らせる。本番イメージにも同じ版が入っているサービスは、
デプロイ (main へのマージで `.github/workflows/deploy.yml`) して `make detection-images` で SBOM を作り直すまで、
Finding は本番イメージの側で開いたまま残る (日次まとめに「SBOM の更新待ち」として出る)。

| 通知 | いつ |
|---|---|
| すぐ (LINE) | 更新・差分検査・CI・PR の作成で止まった / P1 の修正 PR を作った (人がマージする) / マージ後も Finding が閉じない / 自動デプロイが失敗した / トークンの期限まで 30・14・7・3・1 日を切った |
| 日次まとめ | 前回からの PR・マージ・デプロイ・止まった件数、進行中の改修、SBOM の更新待ち |

**有効にする**: `config/remediation.env` に `REMEDIATION_GITHUB_TOKEN` (fine-grained PAT: 対象リポジトリだけ、
Contents・Pull requests の Read and write、Actions・Commit statuses の Read。Workflows は付けない) を書く。
`REMEDIATION_OPEN_PRS=true` にするまでは差分検査まで行って PR は作らない (`dry_run`。`make remediation-status` で中身を見られる)。
リポジトリ側は自動マージを許可し、main のブランチ保護で `CI result` などを必須のチェックにしておく。

## A2・B への読み取り契約

`data/intel.db` を `mode=ro` で開き、次のビューだけを使う (テーブルを直接読まない)。

| ビュー | 内容 |
|---|---|
| `v_advisories` | Advisory + `kev` / `kev_date_added` / `epss` / `epss_percentile`。L4 の記事から作った Advisory (`SPI-...`) も載る |
| `v_advisory_affected` | 影響パッケージ (ecosystem / name / purl / ranges / fixed / versions)。`versions_json` は範囲 (ECOSYSTEM / SEMVER) で判定できない項目 (悪性パッケージなど) だけが持ち、他は NULL |
| `v_advisory_aliases` | 別名 (GHSA・PYSEC・DSA など) |
| `v_report_claims` | L4 の記事の主張と確度 (`status`)、照合に使う Advisory の ID (`advisory_id`)、記事の出典。早期警告に使う |

## 分析 DB の中身

| スキーマ.テーブル | 内容 |
|---|---|
| `marts.mart_source_freshness` | 情報源ごとの最終成功時刻、経過時間、24 時間の実行・失敗件数 |
| `marts.mart_advisory_lead_time` | 同じ CVE が各情報源 (GHSA / PYSEC / KEV ...) に載った時刻と最初からの遅れ |
| `marts.mart_advisories_by_ecosystem` | エコシステム別の件数と深刻度・KEV・修正版ありの内訳 |
| `marts.mart_kev_coverage` | KEV 掲載 CVE のうちパッケージ単位で照合できるもの |
| `marts.mart_daily_changes` | 日別・変化の種類別の件数 |
| `history.snp_advisories` / `history.snp_kev` | dbt snapshot による変更履歴 (SCD2)。EPSS は毎日ほぼ全件動くので対象外 |
| `staging.*` | 運用 DB を型付けしたもの |

```sql
-- 例: 情報源の鮮度
SELECT source, hours_since_success, last_status, failures_24h FROM marts.mart_source_freshness;
-- 例: どの情報源が一番早く載るか
SELECT source_db, count(*) FILTER (WHERE is_first) AS firsts, median(lag_hours) AS median_lag_h
FROM marts.mart_advisory_lead_time GROUP BY 1 ORDER BY firsts DESC;
```

DuckDB の `sqlite` 拡張を使う。初回に extensions.duckdb.org から自動で入る
(Docker イメージにはビルド時に同梱)。

## 既知の制約

- 取得停止のアラートは notify が LINE に送るが、Mac のスリープや Docker Desktop の停止では notify 自体も止まる。
  そちらは引き続き `HEALTHCHECK_PING_BASE` の外部監視 (ping の途絶) で受ける (notify のジョブも `sec-notify_*` に ping する)
- detection が照合するのは origin/main の写し。main にマージするまで、ブランチでの依存の更新は Finding に反映されない。
  写しの更新 (remediation) が止まると古い main を照合し続けるので、notify が `remediation:mirror` として知らせる
- NVD・JVN・ランタイムのリリース情報・OneCRL は未対応
- L4 の確度の判定は、記事のリンク先 (一次情報) を取りに行って確かめることはしない。公式の告知と ID 付きの調査報告だけを `confirmed` にする。
  公式の告知から LLM が誤って読んだ主張も、根拠の 1 文が記事にあれば照合に使われる (P1 になり得る)。誤りなら例外 (`false_positive`) で閉じる
- 既存の `src/collector/` / `src/analyzer/` / `src/notifier/` (data/security.db) は当面そのまま残す。
  A1・A2・notify と役割が重なるので、使っていないことを確かめてから整理する
- ライブラリの中に同梱された C のライブラリ (Python の wheel の `*.libs/` など) は、SBOM に名前が出ないので照合できない
- Cloud Run のイメージの SBOM はホストの `make detection-images` で作る (自動では更新しない)。デプロイ後に実行し忘れると、7 日後から照合時に警告が出る。
  piyolog-analytics・driving-license-bot・fujisawa-info-bot は main へのマージで自動デプロイされる (`.github/workflows/deploy.yml`) ので、
  マージ後の SBOM の更新を忘れやすい
- 開発 PC で照合できるのは OSV にあるもの (npm・PyPI・VS Code / Open VSX の拡張) だけ。Claude Code のプラグイン・スキル、
  ブラウザ拡張、JetBrains のプラグイン、Homebrew は照合しない。OSV への登録より早い告知 (ベンダー・ニュース) は L4 で扱う
- 開発 PC で 48 時間以上ツール一覧を作っていない (旅行などで PC を使っていない) と、取得停止として通知が来る
- Debian の Advisory は Debian 公式のパッケージを前提にしている。Debian 以外の apt リポジトリから入れたものは、既知のもの (NodeSource の nodejs) だけ上流の版で照合し、それ以外は誤検知になり得る
- CVE の無いレコード同士の合流は取り込み順に依存する (CVE のあるものは順序に依存しない)。別名の連鎖は、キーが変わったレコードを辿って付け直す
- OSV 側で削除されたレコードは検出しない (404 は `osv_missing` に残るだけ)
- 止まっていた間の OSV の途中の変化は取り戻せない (OSV は最新版しか配らない)。EPSS は過去日のファイルがあるが、埋め戻しコマンドは未実装
- dbt は運用 DB を ATTACH して読むため、取り込み中に build するとテーブルごとに読む時点が少しずれることがある
- イベントの JSONL ミラーは commit 後に書くので、その間に落ちると JSONL だけ欠ける (正本は各 DB の `events`)
