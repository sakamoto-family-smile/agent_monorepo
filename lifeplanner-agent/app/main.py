import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from config import settings
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from household_page import PAGE as HOUSEHOLD_PAGE
from instrumentation import (
    setup_observability,
    shutdown_observability,
    start_upload_loop,
)
from private_web import create_private_app, serve
from services.analyst.gateway import is_misconfigured
from services.database import close_db, init_db, init_engine
from services.host_guard import HostGuardMiddleware
from services.inbox import inbox_dir
from services.migrate import upgrade_sqlite
from services.receipts.reader import is_misconfigured as is_receipt_misconfigured
from services.scheduler import Scheduler

logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
# httpx は INFO で URL を出す。死活監視の ping URL は秘密なので残さない
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

_IS_LOCAL = settings.app_env == "local"


def _ensure_data_dirs() -> None:
    for dir_path in (settings.data_dir, settings.mf_csv_dir):
        Path(dir_path).mkdir(parents=True, exist_ok=True)
    if settings.inbox_enabled:
        inbox_dir().mkdir(mode=0o700, parents=True, exist_ok=True)


def _warn_if_nobody_allowed() -> None:
    if settings.line_channel_secret and not settings.allowed_line_users:
        logger.warning("ALLOWED_LINE_USER_IDS is empty; LINE messages from everyone are ignored")


def _warn_if_analyst_misconfigured() -> None:
    if is_misconfigured():
        logger.warning(
            "ANALYST_ENABLED but the settings are incomplete (LLM_GATEWAY_URL, LLM_GATEWAY_KEY, "
            "ANALYST_BACKEND, CLAUDE_CODE_OAUTH_TOKEN for claude); questions are not answered"
        )


def _warn_if_receipt_misconfigured() -> None:
    if is_receipt_misconfigured():
        logger.warning(
            "RECEIPT_ENABLED but the settings are incomplete (LLM_GATEWAY_URL, LLM_GATEWAY_KEY, "
            "CLAUDE_CODE_OAUTH_TOKEN); receipts are not accepted"
        )


@asynccontextmanager
async def _scheduler() -> AsyncIterator[None]:
    """BACKUP_ENABLED・INBOX_ENABLED・ANALYST_ENABLED・RECEIPT_ENABLED のどれかのときだけ、定期処理を裏で動かす。"""
    if not (
        settings.backup_enabled
        or settings.inbox_enabled
        or settings.analyst_enabled
        or settings.receipt_enabled
    ):
        yield
        return
    stop = asyncio.Event()
    task = asyncio.create_task(Scheduler().run_forever(stop))
    try:
        yield
    finally:
        stop.set()
        await task


@asynccontextmanager
async def _private_web() -> AsyncIterator[None]:
    """WEB_PORT のときだけ、グラフのページを API とは別のポートで出す。"""
    if not settings.web_port:
        yield
        return
    if not settings.web_allowed_users:
        logger.warning("WEB_ALLOWED_USERS is empty; the web pages are refused to everyone")
    web = create_private_app((HOUSEHOLD_PAGE,), allowed_users=settings.web_allowed_users)
    async with serve(web, port=settings.web_port):
        yield


@asynccontextmanager
async def lifespan(app: FastAPI):
    _ensure_data_dirs()
    _warn_if_nobody_allowed()
    _warn_if_analyst_misconfigured()
    _warn_if_receipt_misconfigured()
    # ローカル開発では SQLAlchemy metadata から直接テーブルを作成する。
    # それ以外は Alembic を使う (SQLite の常駐では起動時に、Postgres ではデプロイの手順で)。
    if not _IS_LOCAL:
        await asyncio.to_thread(upgrade_sqlite, settings.db_url)
    init_engine()
    if _IS_LOCAL:
        await init_db()
    setup_observability()
    await start_upload_loop()
    logger.info("Lifeplanner Agent started (env=%s)", settings.app_env)
    try:
        async with _scheduler(), _private_web():
            yield
    finally:
        await shutdown_observability()
        await close_db()


app = FastAPI(
    title="ライフプランナーエージェント API",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if _IS_LOCAL else None,
    redoc_url="/redoc" if _IS_LOCAL else None,
    openapi_url="/openapi.json" if _IS_LOCAL else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Household-ID"],
)

# 最後に足したものが一番外側になる。ほかの処理より先に Host を確かめる
app.add_middleware(HostGuardMiddleware, allowed_hosts=settings.allowed_hosts)

from routes.anomalies import router as anomalies_router  # noqa: E402
from routes.chat import router as chat_router  # noqa: E402
from routes.health import router as health_router  # noqa: E402
from routes.line import router as line_router  # noqa: E402
from routes.line_liff import (  # noqa: E402
    liff_api_router,
    liff_page_router,
)
from routes.networth import router as networth_router  # noqa: E402
from routes.profile import router as profile_router  # noqa: E402
from routes.scenarios import router as scenarios_router  # noqa: E402
from routes.simulate import router as simulate_router  # noqa: E402
from routes.summary import router as summary_router  # noqa: E402
from routes.transactions import router as transactions_router  # noqa: E402
from routes.upload import router as upload_router  # noqa: E402

app.include_router(upload_router)
app.include_router(transactions_router)
app.include_router(summary_router)
app.include_router(networth_router)
app.include_router(anomalies_router)
app.include_router(profile_router)
app.include_router(scenarios_router)
app.include_router(simulate_router)
app.include_router(chat_router)
app.include_router(line_router)
app.include_router(liff_page_router)
app.include_router(liff_api_router)
app.include_router(health_router)
