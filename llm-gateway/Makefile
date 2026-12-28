# LLM gateway (PROPOSAL-0014)。秘密は config/*.env (git 管理外) にだけ置く。
COMPOSE = docker compose --env-file config/gateway.env --env-file config/langfuse.env

.PHONY: up down ps logs health key panel-key screen-key roster-key household-key fujisawa-key fujisawa-etl-key vertex-sa vertex-rotate vertex-status eval-token eval-logs eval-summary

up:
	$(COMPOSE) up -d

down:
	$(COMPOSE) stop

ps:
	$(COMPOSE) ps

logs:
	$(COMPOSE) logs -f --tail 100 litellm

health:
	@curl -fsS http://127.0.0.1:4000/health/liveliness && echo
	@curl -fsS http://127.0.0.1:3000/api/public/health && echo

# エージェント用のバーチャルキーを発行する。例:
#   make key ALIAS=stock-analysis-agent ENV_FILE=../stock-analysis-agent/config/local.env
key:
	@python3 scripts/issue_key.py $(ALIAS) $(if $(ENV_FILE),--env-file $(ENV_FILE))

# 固定パネル・再実行・外れの要因調べ用のキー (利用者の分析と予算を分ける。PROPOSAL-0018 §4.5)。例:
#   make panel-key ENV_FILE=../stock-analysis-agent/config/local.env
panel-key:
	@python3 scripts/issue_key.py stock-analysis-panel --models stock-analysis,stock-analysis-next,stock-eval-light \
		--budget 100 --rpm 10 --env-name PANEL_LLM_GATEWAY_KEY $(if $(ENV_FILE),--env-file $(ENV_FILE))

# 多段の絞り込みの段 2 (PROPOSAL-0020 PR4) のキー。週 120 件ほどの軽いモデルだけに使う。例:
#   make screen-key ENV_FILE=../stock-analysis-agent/config/local.env
screen-key:
	@python3 scripts/issue_key.py stock-analysis-screen --models stock-screen \
		--budget 20 --rpm 20 --env-name SCREEN_LLM_GATEWAY_KEY $(if $(ENV_FILE),--env-file $(ENV_FILE))

# couple-roster-bot の写真の読み取り用のキー (PROPOSAL-0021 PR5)。roster-ocr だけ、30 日 5 USD、5 回/分。例:
#   make roster-key ENV_FILE=../couple-roster-bot/config/local.env
roster-key:
	@python3 scripts/issue_key.py couple-roster-bot --models roster-ocr \
		--budget 5 --rpm 5 $(if $(ENV_FILE),--env-file $(ENV_FILE))

# lifeplanner-agent の家計の質問とレシート用のキー (PROPOSAL-0022)。household-analyst・household-analyst-claude・household-receipt だけ、30 日 5 USD、20 回/分。例:
#   make household-key ENV_FILE=../lifeplanner-agent/config/local.env
# UPDATE=1 を付けると、発行済みのキーの許可する別名だけを替える
household-key:
	@python3 scripts/issue_key.py lifeplanner-agent --models household-analyst,household-analyst-claude,household-receipt \
		--budget 5 --rpm 20 $(if $(ENV_FILE),--env-file $(ENV_FILE)) $(if $(UPDATE),--update)

# fujisawa-info-bot 用のキー (Vertex AI の別名 fujisawa-* だけ)。30 日 20 USD、120 回/分。例:
#   make fujisawa-key ENV_FILE=../fujisawa-info-bot/config/local.env
ENV_NAME ?= FUJISAWA_INFO_BOT_LLM_GATEWAY_KEY
fujisawa-key:
	@python3 scripts/issue_key.py fujisawa --models fujisawa-embedding,fujisawa-answer \
		--budget 20 --rpm 120 --env-name $(ENV_NAME) $(if $(ENV_FILE),--env-file $(ENV_FILE))

# 知識ベースの ETL (fujisawa-platform) 用のキー。埋め込み (fujisawa-embedding) だけ、30 日 10 USD、120 回/分
# (初回の全件クロールで 3〜4 USD ほど)。キーの名前はボットと分ける (LiteLLM は名前の重複を断る)。例:
#   make fujisawa-etl-key ENV_FILE=../fujisawa-info-bot/config/etl.env
fujisawa-etl-key:
	@python3 scripts/issue_key.py fujisawa-etl --models fujisawa-embedding \
		--budget 10 --rpm 120 --env-name FUJISAWA_ETL_LLM_GATEWAY_KEY $(if $(ENV_FILE),--env-file $(ENV_FILE))

# Vertex AI 専用のサービスアカウント (README「Vertex AI」)。鍵の中身は画面に出さない。
# vertex-sa: ロール・SA を作り、鍵が無ければ作って litellm を作り直す (初回)
# vertex-rotate: 新しい鍵に替えて litellm を作り直し、古い鍵を消す (90 日ごと)
VERTEX_SA = VERTEX_PROJECT="$$(grep '^VERTEX_PROJECT=' config/gateway.env | cut -d= -f2-)" scripts/vertex_sa.sh

vertex-sa:
	@$(VERTEX_SA) setup
	@if [ ! -f config/vertex/vertex-sa.json ]; then $(VERTEX_SA) rotate && $(COMPOSE) up -d --force-recreate litellm; fi
	@$(VERTEX_SA) status

vertex-rotate:
	@$(VERTEX_SA) rotate
	$(COMPOSE) up -d --force-recreate litellm
	@$(VERTEX_SA) prune
	@$(VERTEX_SA) status

vertex-status:
	@$(VERTEX_SA) status

# llm-eval がエージェントの内部 API を読むためのトークンを作り、両方の env に書く (画面には出さない)。例:
#   make eval-token ENV_FILE=../stock-analysis-agent/config/local.env
eval-token:
	@python3 scripts/issue_eval_token.py --agent-env-file $(ENV_FILE) --eval-env-file config/eval.env

eval-logs:
	$(COMPOSE) logs -f --tail 100 llm-eval

eval-summary:
	$(COMPOSE) exec llm-eval llm-eval summary
