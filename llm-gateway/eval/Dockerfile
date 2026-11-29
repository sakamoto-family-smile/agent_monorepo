# llm-eval (PROPOSAL-0014 / 0018)。build context はこのディレクトリ。
FROM python:3.12-slim-bookworm AS builder

ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=0 PYTHONDONTWRITEBYTECODE=1
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY llm_eval ./llm_eval
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH" TZ=Asia/Tokyo
RUN useradd --create-home --uid 10001 eval && mkdir /data && chown eval /data
COPY --from=builder /app/.venv /app/.venv
USER eval
WORKDIR /app
ENTRYPOINT ["llm-eval"]
CMD ["serve"]
