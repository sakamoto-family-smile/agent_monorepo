# fujisawa-info-bot 開発用ショートカット。
# Phase 0 では最低限のコマンドのみ。 Phase 1+ で deploy / cloudbuild ターゲットを追加予定。

.PHONY: install test lint run clean \
	local-init-secrets local-up local-up-private local-down local-logs local-ps local-config local-etl local-reindex local-etl-install local-etl-uninstall local-etl-status

install:
	uv sync --dev

test:
	uv run pytest tests/ -q

lint:
	uv run ruff check app tests

# ローカル起動 (Phase 0: /health のみ)。 Phase 1 で LINE webhook 起動例を追加する。
run:
	uv run uvicorn app.main:app --reload --port 8080

clean:
	rm -rf .pytest_cache .ruff_cache __pycache__ app/__pycache__ tests/__pycache__

# ---- ローカル本番 (Mac mini 常駐) ----------------------------------------
# 設定: config/{local,etl,db}.env (+ Funnel を使うなら config/tailscale.env)。雛形は *.env.example
# LLM gateway (../llm-gateway) を先に make up しておく

LOCAL_COMPOSE := docker compose -f docker-compose.local.yml
LOCAL_DATA := $${FUJISAWA_LOCAL_DATA_DIR:-data/local}

# DB のパスワードを作って config/*.env に書く (初回だけ。値は表示しない)
local-init-secrets:
	scripts/local/init_secrets.sh

local-up:
	mkdir -p $(LOCAL_DATA)/backups $(LOCAL_DATA)/pdf-archive
	$(LOCAL_COMPOSE) --profile public up -d --build

local-up-private:
	mkdir -p $(LOCAL_DATA)/backups $(LOCAL_DATA)/pdf-archive
	$(LOCAL_COMPOSE) up -d --build db bot

# db の volume (fujisawa_pg) は残す。消すと知識ベースを作り直すことになる
local-down:
	$(LOCAL_COMPOSE) --profile public down

local-logs:
	$(LOCAL_COMPOSE) --profile public logs -f

local-ps:
	$(LOCAL_COMPOSE) --profile public ps

# compose の設定を展開して検証する (秘密情報は出さない)
local-config:
	$(LOCAL_COMPOSE) --profile public --profile etl config --quiet && echo "docker-compose.local.yml: OK"

# 知識ベースの ETL を 1 回動かす。例: make local-etl JOB=weekly_crawl (ARGS="--dry-run" も可)
local-etl:
	@test -n "$(JOB)" || { echo "JOB=weekly_crawl のように指定してください" >&2; exit 2; }
	mkdir -p $(LOCAL_DATA)/pdf-archive
	$(LOCAL_COMPOSE) --profile etl run --rm --build etl $(JOB) $(ARGS)

# ivfflat は作った時点のデータで区切り (lists) を決めるので、空のテーブルに作った初期化直後の索引では
# 近いページを取りこぼす。初回の weekly_crawl の後 (と、ページ数が大きく変わった後) に作り直す
local-reindex:
	$(LOCAL_COMPOSE) exec db psql -v ON_ERROR_STOP=1 -U fujisawa_etl_user -d fujisawa_kb_db \
		-c "REINDEX INDEX pages_embedding_ivfflat" -c "REINDEX INDEX pdf_documents_embedding_ivfflat" -c "ANALYZE pages, pdf_documents"

# weekly_crawl → 索引の作り直しを launchd で週 1 回 (既定は日曜 03:00)。scripts/local/etl_launchd.sh
local-etl-install:
	scripts/local/etl_launchd.sh install

local-etl-uninstall:
	scripts/local/etl_launchd.sh uninstall

local-etl-status:
	scripts/local/etl_launchd.sh status
