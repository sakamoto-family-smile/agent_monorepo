"""起動時の Alembic migration (SQLite で常駐するときだけ)。

Postgres では、複数のインスタンスが同時に走らせないよう、デプロイの手順の中で実行する。
"""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config

logger = logging.getLogger(__name__)

_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "infra" / "migrations"
_SQLITE_ASYNC_PREFIX = "sqlite+aiosqlite:"


def upgrade_sqlite(db_url: str) -> bool:
    """同期処理 (asyncio.to_thread で呼ぶ)。SQLite 以外は何もせず False。"""
    if not db_url.startswith(_SQLITE_ASYNC_PREFIX):
        return False
    # alembic.ini を渡さない (渡すとアプリのログ設定が書き換わる)
    cfg = Config()
    cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
    sync_url = db_url.replace(_SQLITE_ASYNC_PREFIX, "sqlite:", 1)
    cfg.set_main_option("sqlalchemy.url", sync_url.replace("%", "%%"))
    command.upgrade(cfg, "head")
    logger.info("DB schema is up to date")
    return True
