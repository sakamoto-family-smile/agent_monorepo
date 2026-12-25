# syntax=docker/dockerfile:1.7
#
# lifeplanner-agent のイメージ (Mac mini の常駐と、開発用の docker compose で使う)。
#
# build (リポジトリルートから。analytics-platform / llm-client を path dep で参照するため):
#   docker build -f lifeplanner-agent/Dockerfile -t lifeplanner-agent:local .

# ---------------------------------------------------------------------------
# Stage 1: builder (uv で依存だけの venv を作る)
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS builder

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=0 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /uvx /usr/local/bin/

# pyproject.toml の path 解決 (../analytics-platform, ../llm-client) に合わせて並べる
COPY analytics-platform/pyproject.toml analytics-platform/README.md /app/analytics-platform/
COPY analytics-platform/analytics_platform /app/analytics-platform/analytics_platform
COPY llm-client/pyproject.toml llm-client/README.md /app/llm-client/
COPY llm-client/llm_client /app/llm-client/llm_client
COPY lifeplanner-agent/pyproject.toml lifeplanner-agent/uv.lock* lifeplanner-agent/README.md /app/lifeplanner-agent/

WORKDIR /app/lifeplanner-agent
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-install-project --no-dev --no-editable

# ---------------------------------------------------------------------------
# Stage 2: runtime
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS runtime

# tini: SIGTERM を uvicorn に届ける / curl: HEALTHCHECK / tzdata: 日次処理は TZ の時刻で動く
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        tini ca-certificates curl sqlite3 tzdata && \
    rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/lifeplanner-agent/app \
    PATH="/app/lifeplanner-agent/.venv/bin:${PATH}" \
    PORT=8080

WORKDIR /app/lifeplanner-agent

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin runner

COPY --from=builder /app/lifeplanner-agent/.venv .venv
COPY lifeplanner-agent/app app
COPY lifeplanner-agent/infra infra
COPY lifeplanner-agent/alembic.ini alembic.ini
# 参照用の表だけを入れる (家計データは volume で渡し、イメージには入れない)
COPY lifeplanner-agent/data/benchmarks data/benchmarks
COPY lifeplanner-agent/data/category_mappings data/category_mappings
COPY lifeplanner-agent/data/tax_tables data/tax_tables

USER runner

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
# 家計データを置くので、作るファイルは本人だけが読めるようにする (umask 077)
CMD ["sh", "-c", "umask 077 && exec uvicorn main:app --app-dir app --host 0.0.0.0 --port ${PORT:-8080}"]
