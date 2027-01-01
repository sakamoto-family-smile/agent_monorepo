.PHONY: help setup install env auth db-init \
        dashboard proxy collector analyzer digest \
        scan-mcp scan-skills redteam cron \
        test clean logs \
        vuln-migrate intel-bootstrap intel-osv intel-osv-full intel-kev intel-epss intel-reports intel-extract intel-claims \
        llm-check llm-run llm-eval \
        intel-health remediation-mirror remediation-status remediation-retry detection-scan detection-findings detection-running detection-images detection-host host-inventory-install host-inventory-uninstall host-check host-health hostcheck-install hostcheck-uninstall detection-exceptions notify-test notify-digest notify-news notify-news-weekly notify-health analytics duck-ui up down ps logs-vuln

# ── defaults ────────────────────────────────────────────────────────────────
DASHBOARD_PORT ?= 8000
PROXY_PORT     ?= 8080
MCP_TARGET_URL ?= http://localhost:3000

# ── help ────────────────────────────────────────────────────────────────────
help:
	@echo ""
	@echo "Usage: make <target>"
	@echo ""
	@echo "  Setup"
	@echo "    setup        Full first-time setup (install + env + auth + db-init)"
	@echo "    install      Install Python dependencies (uv sync)"
	@echo "    env          Copy .env.example → config/.env  (skip if exists)"
	@echo "    auth         Authenticate with Google Cloud (ADC for Vertex AI)"
	@echo "    db-init      Initialize / migrate the SQLite database"
	@echo ""
	@echo "  Services"
	@echo "    dashboard    Start web dashboard  (port $(DASHBOARD_PORT))"
	@echo "    proxy        Start MCP proxy      (port $(PROXY_PORT))"
	@echo "    collector    Fetch latest CVEs from NVD / GitHub Advisory / OSV"
	@echo "    analyzer     Match CVEs to inventory and run LLM analysis"
	@echo "    digest       Send daily notification digest"
	@echo ""
	@echo "  Scanning"
	@echo "    scan-mcp     Scan .mcp.json files for risks"
	@echo "    scan-skills  Scan skills directories"
	@echo "    redteam      Run red team tests (requires Node.js + ANTHROPIC_API_KEY)"
	@echo "    cron         Install cron jobs for automated collection"
	@echo ""
	@echo "  Vulnerability response (A1 intel / analytics) — data/ 配下にローカル集約"
	@echo "    up             docker compose up -d --build (intel + analytics を常駐)"
	@echo "    down           docker compose down"
	@echo "    ps / logs-vuln docker compose の状態 / ログ"
	@echo "    (以下の書き込みを伴うコマンドは docker compose run でコンテナ内から実行する)"
	@echo "    vuln-migrate   SQLite 3 ファイル (intel/detection/remediation) を最新スキーマに"
	@echo "    intel-bootstrap 初回全量取り込み (OSV 全エコシステム + KEV + EPSS、再開可)"
	@echo "    intel-osv      OSV 差分取得       intel-osv-full  OSV 全量の再取得"
	@echo "    intel-kev      CISA KEV           intel-epss      FIRST EPSS"
	@echo "    intel-reports  注意喚起・公式の告知・調査会社のフィード (config/feeds.yaml)"
	@echo "    intel-extract  記事の抽出の受け渡し (extractor の結果を取り込み、確度を判定し、新しい記事を依頼する)"
	@echo "    intel-claims   記事から抜き出した主張と確度の一覧 (ARGS=\"--all --limit 100\")"
	@echo "    llm-check      config/llm.env のトークンで LLM を呼べるか確かめる (架空の記事 1 件)"
	@echo "    llm-run        抽出待ちの記事を今すぐ処理する (LIMIT=件数。1 日の上限は守る。常駐は夜だけ動く)"
	@echo "    llm-eval       評価用の記事で抜き出しの精度を見る (プロバイダ・モデル・指示を変えたとき)"
	@echo "    intel-health   情報源ごとの最終成功時刻 (古ければ exit 1)"
	@echo "    remediation-mirror origin/main の写し (detection が照合するモノレポ) を今すぐ最新に"
	@echo "    remediation-status 写しと自動改修の状態   remediation-retry ARGS='--service <id>'  失敗した版の記録を消してやり直させる"
	@echo "    detection-scan lockfile・本番イメージを照合して findings を更新  detection-findings  未対応の Finding 一覧"
	@echo "    detection-running 動いているコンテナのイメージの SBOM を作る (ホストで docker を使う。host-check と一緒に 1 時間ごとに動く)"
	@echo "    detection-images Cloud Run のイメージの SBOM を作る (ホストで gcloud・docker を使う。Cloud Run を再開したときだけ)"
	@echo "    detection-host   開発 PC のツール一覧を作る (ホストで実行)。定期実行は host-inventory-install (launchd、1 日 1 回)"
	@echo "    host-check       Mac とコンテナの状態を集める (ホストで実行。ARGS='--only macos' で表示だけ)。定期実行は hostcheck-install (launchd、1 時間ごと)"
	@echo "    host-health      直近 24 時間の収集を確かめる (止まっている・確認できない項目があれば exit 1)"
	@echo "    detection-exceptions ARGS='list|add ...|revoke <id>'  例外 (誤検知・リスク受容) の管理"
	@echo "    notify-test    LINE にテスト送信   notify-digest  日次まとめを今すぐ送る   notify-health  監視項目の状態"
	@echo "    notify-news    重大ニュースを今すぐ送る (DRY_RUN=1 で表示だけ)"
	@echo "    notify-news-weekly 前の週の週次まとめの Issue を今すぐ作る (DRY_RUN=1 で本文を表示だけ)"
	@echo "    analytics      dbt build → data/security.duckdb を差し替え"
	@echo "    duck-ui        DuckDB UI を読み取り専用で開く (http://localhost:4213)"
	@echo ""
	@echo "  Dev"
	@echo "    test         Run test suite"
	@echo "    logs         Tail live log output"
	@echo "    clean        Remove __pycache__ and .pyc files"
	@echo ""

# ── setup ───────────────────────────────────────────────────────────────────
setup: install env auth db-init
	@echo ""
	@echo "✓ Setup complete. Run 'make dashboard' to start."

install:
	uv sync

env:
	@if [ -f config/.env ]; then \
		echo "config/.env already exists — skipping. Edit it manually if needed."; \
	else \
		cp config/.env.example config/.env; \
		echo "config/.env created. Open it and fill in your values."; \
	fi

auth:
	gcloud auth application-default login

db-init:
	uv run python -m src.db.migrations

# ── services ────────────────────────────────────────────────────────────────
dashboard:
	uv run uvicorn src.dashboard.app:app --host 0.0.0.0 --port $(DASHBOARD_PORT) --reload

proxy:
	MCP_TARGET_URL=$(MCP_TARGET_URL) \
	  uv run uvicorn src.proxy.server:app --host 0.0.0.0 --port $(PROXY_PORT) --reload

collector:
	uv run python -m src.collector.main

analyzer:
	uv run python -m src.analyzer.main

digest:
	uv run python -m src.notifier.digest

# ── scanning ────────────────────────────────────────────────────────────────
scan-mcp:
	./scripts/scan-mcp.sh

scan-skills:
	./scripts/scan-skills.sh

redteam:
	./scripts/redteam.sh

cron:
	./scripts/setup-cron.sh

# ── vulnerability response (A1 intel / analytics) ───────────────────────────
# SQLite への書き込みはコンテナ内からだけ行う (ホストと VM をまたいだ WAL 共有を避ける)。
# 常駐中の intel と同時に走らせても、data/.locks のロックで片方がすぐ失敗する
COMPOSE   = HOST_UID=$$(id -u) HOST_GID=$$(id -g) docker compose
INTEL_RUN = $(COMPOSE) run --rm --no-deps intel python -m src.intel

up:
	mkdir -p data/llm/in data/llm/out data/llm/state data/remediation/jobs/in data/remediation/jobs/out
	$(COMPOSE) up -d --build

down:
	docker compose down

ps:
	docker compose ps

logs-vuln:
	docker compose logs -f --tail=100 intel analytics

vuln-migrate:
	$(COMPOSE) run --rm --no-deps migrate

intel-bootstrap:
	$(INTEL_RUN) bootstrap

intel-osv:
	$(INTEL_RUN) osv

intel-osv-full:
	$(INTEL_RUN) osv-full

intel-kev:
	$(INTEL_RUN) kev

intel-epss:
	$(INTEL_RUN) epss

intel-reports:
	$(INTEL_RUN) reports

intel-extract:
	$(INTEL_RUN) extract

intel-claims:
	$(INTEL_RUN) claims $(ARGS)

intel-health:
	$(INTEL_RUN) health

# L4: extractor コンテナで動かす (config/llm.env のトークンを使う。DB には触らない)
LLM_RUN = $(COMPOSE) run --rm --no-deps extractor python -m src.llm

llm-check:
	$(LLM_RUN) check

llm-run:
	$(LLM_RUN) run $(if $(LIMIT),--limit $(LIMIT))

llm-eval:
	$(LLM_RUN) eval

remediation-mirror:
	$(COMPOSE) run --rm --no-deps remediation python -m src.remediation mirror

remediation-status:
	$(COMPOSE) run --rm --no-deps remediation python -m src.remediation status

remediation-retry:
	$(COMPOSE) run --rm --no-deps remediation python -m src.remediation retry $(ARGS)

detection-scan:
	$(COMPOSE) run --rm --no-deps detection python -m src.detection scan

detection-findings:
	$(COMPOSE) run --rm --no-deps detection python -m src.detection findings

detection-exceptions:
	$(COMPOSE) run --rm --no-deps detection python -m src.detection exceptions $(ARGS)

notify-test:
	$(COMPOSE) run --rm --no-deps notify python -m src.notify test

notify-digest:
	$(COMPOSE) run --rm --no-deps notify python -m src.notify digest

notify-news:
	$(COMPOSE) run --rm --no-deps notify python -m src.notify news $(if $(DRY_RUN),--dry-run,)

notify-news-weekly:
	$(COMPOSE) run --rm --no-deps notify python -m src.notify news-weekly $(if $(DRY_RUN),--dry-run,)

notify-health:
	$(COMPOSE) run --rm --no-deps notify python -m src.notify health

# ホストで実行する (docker を使う。SQLite には触らず data/sbom/images/ に書くだけ)。1 時間ごとの host-check でも動く
detection-running:
	uv run python -m src.detection running

# ホストで実行する (gcloud の認証と docker を使う。SQLite には触らず data/sbom/images/ に書くだけ)
detection-images:
	mkdir -p data/sbom/images
	uv run python -m src.detection images

# ホストで実行する (ホームディレクトリのエディタ拡張・npm・MCP の設定を読む。data/sbom/hosts/ に書くだけ)
detection-host:
	uv run python -m src.detection host

host-inventory-install:
	scripts/host-inventory-launchd.sh install

host-inventory-uninstall:
	scripts/host-inventory-launchd.sh uninstall

# ホストで実行する (macOS と docker の状態を読む。data/host/snapshots/ に書くだけ)
host-check:
	scripts/hostcheck.sh $(ARGS)

host-health:
	uv run python -m src.hostcheck health

hostcheck-install:
	scripts/hostcheck-launchd.sh install

hostcheck-uninstall:
	scripts/hostcheck-launchd.sh uninstall

analytics:
	$(COMPOSE) run --rm --no-deps analytics python -m src.analytics build

duck-ui:
	uv run python -m src.analytics ui

# ── dev ─────────────────────────────────────────────────────────────────────
test:
	uv run pytest

logs:
	tail -f logs/*.jsonl 2>/dev/null || echo "No log files found in logs/"

clean:
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null; \
	find . -name "*.pyc" -delete 2>/dev/null; \
	echo "Cleaned."
