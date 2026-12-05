.PHONY: help install test test-pg lint up up-private down ps logs sh-db add search richmenu richmenu-image export import-sheet import-csv backup-now offsite offsite-install offsite-uninstall

# local.env に LLM_GATEWAY_URL があれば、写真の読み取りで llm-gateway のネットワークに入る
OCR_COMPOSE := $(shell grep -qs '^LLM_GATEWAY_URL=.' config/local.env && echo -f docker-compose.yml -f docker-compose.ocr.yml)
COMPOSE = HOST_UID=$$(id -u) HOST_GID=$$(id -g) docker compose $(OCR_COMPOSE)
PG_TEST_URL = postgresql+psycopg://postgres:postgres@127.0.0.1:55433/postgres

help:
	@echo "  install     依存をインストール (uv sync)"
	@echo "  test        テスト (SQLite のみ)"
	@echo "  test-pg     テスト (SQLite と Postgres。docker で Postgres を一時的に立てる)"
	@echo "  lint        ruff"
	@echo "  up          backend + Funnel (LINE から届く) で起動"
	@echo "  up-private  backend のみで起動 (Funnel なし)"
	@echo "  down / ps / logs"
	@echo "  sh-db       コンテナの中で roster.db を読み取り専用で開く (ホストからは開かない)"
	@echo "  add ARGS='--name … --address … --relation 親戚'  動作確認用に 1 人登録する"
	@echo "  search Q=山田"
	@echo "  export      スプレッドシートへ書き出す ([FORCE=1] で取り込んでいない変更を捨てる)"
	@echo "  import-sheet [APPLY=1]       スプレッドシートの取り込み (読み取りだけ / 既定の扱いで確定)"
	@echo "  import-csv FILE=… [APPLY=1]  CSV の取り込み (data/ に置いたファイル)"
	@echo "  backup-now  今日のバックアップを今すぐ作る (data/backup/)"
	@echo "  offsite     外部 SSD にコピー (ROSTER_OFFSITE_DIR=...)。offsite-install で毎日 4:40 に"
	@echo "  richmenu    リッチメニューを LINE に登録する (config/local.env の LIFF_ID を使う)"
	@echo "  richmenu-image  リッチメニューの画像を作り直す"

install:
	uv sync

test:
	uv run pytest

test-pg:
	docker run --rm -d -p 55433:5432 -e POSTGRES_PASSWORD=postgres --name roster-test-pg postgres:16 >/dev/null
	@trap 'docker stop roster-test-pg >/dev/null' EXIT; \
	  until docker exec roster-test-pg pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done; \
	  ROSTER_TEST_POSTGRES_URL=$(PG_TEST_URL) uv run pytest

lint:
	uv run ruff check app tests migrations

up:
	mkdir -p data
	$(COMPOSE) --profile public up -d --build

up-private:
	mkdir -p data
	$(COMPOSE) up -d --build backend

down:
	$(COMPOSE) --profile public down

ps:
	$(COMPOSE) --profile public ps

logs:
	$(COMPOSE) --profile public logs -f --tail=100

sh-db:
	$(COMPOSE) exec backend sqlite3 -readonly /data/roster.db

add:
	$(COMPOSE) exec backend python -m app.cli add $(ARGS)

search:
	$(COMPOSE) exec backend python -m app.cli search "$(Q)"

richmenu:
	uv run --with httpx python scripts/setup_richmenu.py

richmenu-image:
	uv run --no-project --with pillow python scripts/make_richmenu_image.py --font "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc"

export:
	$(COMPOSE) exec backend python -m app.cli export $(if $(FORCE),--force)

backup-now:
	$(COMPOSE) exec backend python -m app.cli backup

offsite:
	scripts/offsite_backup.sh copy

offsite-install:
	scripts/offsite_backup.sh install

offsite-uninstall:
	scripts/offsite_backup.sh uninstall

import-sheet:
	$(COMPOSE) exec backend python -m app.cli import-sheet $(if $(APPLY),--apply)

# CSV はコンテナから見える data/ に置く (例: data/import/nenga.csv → FILE=import/nenga.csv)
import-csv:
	$(COMPOSE) exec backend python -m app.cli import-csv /data/$(FILE) $(if $(APPLY),--apply)
