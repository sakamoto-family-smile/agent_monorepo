# llm-eval (PROPOSAL-0014 / 0018 / 0020)。build context はこのディレクトリ。
# path dep の stock-factors (リポジトリルート) は追加の build context `factors` で渡す:
#   docker build --build-context factors=../../stock-factors -t llm-eval:local .
# (compose は additional_contexts で渡す)
FROM python:3.12-slim-bookworm AS builder

ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=0 PYTHONDONTWRITEBYTECODE=1
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/
# pyproject の ../../stock-factors が /stock-factors になるよう、/app/eval で build する
COPY --from=factors pyproject.toml /stock-factors/pyproject.toml
COPY --from=factors stock_factors /stock-factors/stock_factors
WORKDIR /app/eval
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY llm_eval ./llm_eval
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PATH="/app/eval/.venv/bin:$PATH" TZ=Asia/Tokyo
RUN useradd --create-home --uid 10001 eval && mkdir /data && chown eval /data
COPY --from=builder /app/eval/.venv /app/eval/.venv
USER eval
WORKDIR /app
ENTRYPOINT ["llm-eval"]
CMD ["serve"]
