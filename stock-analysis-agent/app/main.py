import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from config import settings
from instrumentation import (
    setup_observability,
    shutdown_observability,
    start_upload_loop,
)
from services.database import init_db
from services.db_engine import dispose_engine
from services.scheduler import start_scheduler, stop_scheduler

logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
logger = logging.getLogger(__name__)


def _ensure_data_dirs() -> None:
    """Create required data directories."""
    for dir_path in [
        settings.data_dir,
        settings.charts_dir,
        settings.reports_dir,
        settings.cache_dir,
        settings.dictionaries_dir,
    ]:
        Path(dir_path).mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    _ensure_data_dirs()
    await init_db()
    setup_observability()
    await start_upload_loop()
    # ローカル常駐時の定期処理 (EDINET index / backup / 死活監視)。GCP では既定で無効 (PROPOSAL-0013)
    await start_scheduler()
    logger.info("Stock Analysis Agent started (env=%s)", settings.app_env)
    try:
        yield
    finally:
        await stop_scheduler()
        await shutdown_observability()
        await dispose_engine()


_docs_enabled = settings.enable_api_docs
app = FastAPI(
    title="株価分析エージェント API",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

from routes.analysis import router as analysis_router
from routes.funds import router as funds_router
from routes.internal import router as internal_router
from routes.line import router as line_router
from routes.media import router as media_router
from routes.reports import router as reports_router
from routes.screener import router as screener_router
from routes.tasks import router as tasks_router

# 旧 Web フロントエンド向け API は認証がないため、本番 (LINE 専用運用) ではマウントしない。
if settings.enable_web_api:
    app.include_router(analysis_router, prefix="/api")
    app.include_router(reports_router, prefix="/api")
    app.include_router(screener_router, prefix="/api")
    app.include_router(funds_router, prefix="/api")
app.include_router(line_router, prefix="/api")
app.include_router(media_router, prefix="/api")
app.include_router(tasks_router, prefix="/api")
# 評価サービス向け。トークンを設定したときだけ出す (PROPOSAL-0018)
if settings.internal_api_token:
    app.include_router(internal_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "stock-analysis-agent"}
