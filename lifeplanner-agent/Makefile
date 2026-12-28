.PHONY: install sync run test lint format check clean help
.PHONY: local-up local-up-private local-down local-logs local-ps local-config backup-now receipt-accuracy offsite offsite-install offsite-uninstall local-data-dir

PYTHON ?= uv run
APP_PORT ?= 8001
LOCAL_DATA_DIR = $(or $(LIFEPLANNER_LOCAL_DATA_DIR),data/local)
COMPOSE = HOST_UID=$$(id -u) HOST_GID=$$(id -g) docker compose -f docker-compose.local.yml

help:
	@echo "Targets:"
	@echo "  install   - sync dependencies (incl. dev)"
	@echo "  sync      - sync dependencies (prod only)"
	@echo "  run       - run the API on :$(APP_PORT) with reload"
	@echo "  test      - run pytest"
	@echo "  lint      - ruff check"
	@echo "  format    - ruff format + fix"
	@echo "  check     - lint + tests"
	@echo "  clean     - remove caches"
	@echo ""
	@echo "Mac mini での常駐 (PROPOSAL-0022):"
	@echo "  local-up          backend + Funnel (LINE から届く) で起動"
	@echo "  local-up-private  backend のみで起動 (Funnel なし)"
	@echo "  local-down / local-logs / local-ps / local-config"
	@echo "  backup-now        今日のバックアップを今すぐ作る (data/local/backup/)"
	@echo "  receipt-accuracy  レシートの読み取りの精度 (AGAIN=10 で新しい 10 枚を読み直す)"
	@echo "  offsite           外部 SSD にコピー (LIFEPLANNER_OFFSITE_DIR=...)。offsite-install で毎日 4:50 に"

install:
	uv sync

sync:
	uv sync --no-dev

run:
	$(PYTHON) uvicorn main:app --host 127.0.0.1 --port $(APP_PORT) --app-dir app --reload

test:
	$(PYTHON) pytest tests/ -v

lint:
	$(PYTHON) ruff check app tests

format:
	$(PYTHON) ruff check --fix app tests
	$(PYTHON) ruff format app tests

check: lint test

clean:
	rm -rf .pytest_cache .ruff_cache .mypy_cache **/__pycache__

# 家計データと秘密情報を、本人だけが読めるようにする
local-data-dir:
	@mkdir -p "$(LOCAL_DATA_DIR)/inbox" && chmod 700 "$(LOCAL_DATA_DIR)"
	@for f in config/local.env config/tailscale.env; do if [ -f "$$f" ]; then chmod 600 "$$f"; fi; done

local-up: local-data-dir
	$(COMPOSE) --profile public up -d --build

local-up-private: local-data-dir
	$(COMPOSE) up -d --build backend

local-down:
	$(COMPOSE) --profile public down

local-logs:
	$(COMPOSE) --profile public logs -f --tail=100

local-ps:
	$(COMPOSE) --profile public ps

# 中身 (秘密情報) は出さず、形だけを確かめる
local-config:
	$(COMPOSE) --profile public config --quiet

backup-now:
	$(COMPOSE) exec backend python -m services.backup

receipt-accuracy:
	$(COMPOSE) exec backend python -m services.receipts.accuracy $(if $(AGAIN),--again $(AGAIN))

offsite:
	scripts/offsite_backup.sh copy

offsite-install:
	scripts/offsite_backup.sh install

offsite-uninstall:
	scripts/offsite_backup.sh uninstall
