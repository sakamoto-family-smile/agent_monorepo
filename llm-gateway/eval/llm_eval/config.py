"""設定。すべて環境変数から読む (秘密は compose の env_file にだけ置く)。"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    database_url: str
    agent_api_url: str
    agent_api_token: str
    langfuse_host: str
    langfuse_public_key: str
    langfuse_secret_key: str
    scoring_enabled: bool
    langfuse_enabled: bool
    neutral_k: float
    ingest_interval_min: int
    score_time: str  # JST の HH:MM
    notify_enabled: bool
    weekly_weekday: int  # 0=月 … 5=土
    weekly_time: str  # JST の HH:MM
    annotation_queue: str  # 空なら Annotation Queue に入れない
    news_cause_enabled: bool  # 要因が不明な外れを、エージェントにニュースで調べてもらう
    news_cause_max: int  # 1 回の採点で調べる件数の上限

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            database_url=os.environ.get("EVAL_DATABASE_URL", "sqlite:////data/llm-eval.db"),
            agent_api_url=os.environ.get("AGENT_API_URL", "http://stock-analysis-agent:8080").rstrip("/"),
            agent_api_token=os.environ.get("AGENT_API_TOKEN", ""),
            langfuse_host=os.environ.get("LANGFUSE_HOST", "http://langfuse-web:3000").rstrip("/"),
            langfuse_public_key=os.environ.get("LANGFUSE_PUBLIC_KEY", ""),
            langfuse_secret_key=os.environ.get("LANGFUSE_SECRET_KEY", ""),
            scoring_enabled=_bool("EVAL_SCORING_ENABLED", True),
            langfuse_enabled=_bool("EVAL_LANGFUSE_ENABLED", True),
            # 中立の幅 ±k·σ·√21 の k。`llm-eval calibrate-k` で固定パネルの過去 3 年から決めた値
            neutral_k=float(os.environ.get("EVAL_NEUTRAL_K", "0.44")),
            ingest_interval_min=int(os.environ.get("EVAL_INGEST_INTERVAL_MIN", "60")),
            score_time=os.environ.get("EVAL_SCORE_TIME", "18:30"),
            # LINE 通知 (エージェントの /internal/notify 経由)。false ならログに残すだけ
            notify_enabled=_bool("EVAL_NOTIFY_ENABLED", True),
            weekly_weekday=int(os.environ.get("EVAL_WEEKLY_WEEKDAY", "5")),
            weekly_time=os.environ.get("EVAL_WEEKLY_TIME", "12:00"),
            annotation_queue=os.environ.get("EVAL_ANNOTATION_QUEUE", "stock-analysis-review"),
            # エージェント側に NEWS_CAUSE_MODEL (gateway の軽いモデル) が要る。既定は止めておく
            news_cause_enabled=_bool("EVAL_NEWS_CAUSE_ENABLED", False),
            news_cause_max=int(os.environ.get("EVAL_NEWS_CAUSE_MAX", "10")),
        )
